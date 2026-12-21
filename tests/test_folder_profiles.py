"""Folder profiles are library data, independent of the device using them."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from db.backup import restore_backup, save_backup
from db.database import Database
from db.folder_profiles import delete_profile, profiles, save_profile


class FolderProfilesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "library.db"
        self.db = Database(str(self.path))
        self.links = (("/Users/me/项目", "D:/Work #1"), ("/Volumes/数据", r"F:\资料\测试 & notes"))

    def test_lazy_creation_and_validation_before_writes(self):
        before = self.path.read_bytes()
        self.assertEqual(profiles(self.db), ())
        for name in (" ", "a\nb", "原始路径", "Original Paths", None):
            with self.assertRaises(ValueError):
                save_profile(self.db, name, ())
        for bad in (None, {}, ["ab"], [["/a"]], [["/a", 1]], [("C:other", "/x")],
                    [("/a", r"X:\a\..\b")], [("/a/../b", "D:/dir")], [("/", "/a")],
                    [("/a", "D:/")], [("//server/share", "/a")], [("/a", "https://example.org")]):
            with self.subTest(pairs=bad), self.assertRaises(ValueError):
                save_profile(self.db, "Test", bad)
        self.assertEqual(self.path.read_bytes(), before)

    def test_preserve_spelling_order_and_independent_profile_identity(self):
        mac = save_profile(self.db, " Mac ", [])
        win = save_profile(self.db, "Office", list(self.links))
        self.assertEqual(mac.name, "Mac")
        self.assertNotEqual(mac.id, win.id)
        self.assertEqual(win.pairs, self.links)
        with self.assertRaises(ValueError):
            save_profile(self.db, " MAC ", ())
        with self.assertRaises(ValueError):
            save_profile(self.db, "Mac", (), original=win)
        changed = save_profile(self.db, "Home", win.pairs[::-1], original=win)
        self.assertEqual(changed.id, win.id)
        self.assertEqual(profiles(Database(str(self.path))), (mac, changed))
        with self.assertRaises(ValueError):
            save_profile(self.db, "Old", (), original=win)
        with self.assertRaises(ValueError):
            delete_profile(self.db, win)
        delete_profile(self.db, mac)
        with self.assertRaises(ValueError):
            save_profile(self.db, "Old Mac", (), original=mac)
        self.assertEqual(profiles(self.db), (changed,))

    def test_backup_restore_and_copy(self):
        profile = save_profile(self.db, "Windows", self.links)
        backup = self.root / "backup.db"
        save_backup(self.db, backup)
        self.assertEqual(profiles(Database(str(backup))), (profile,))
        delete_profile(self.db, profile)
        self.assertEqual(profiles(self.db), ())
        restore_backup(self.db, backup)
        self.assertEqual(profiles(self.db), (profile,))

    def test_unknown_table_and_invalid_json_are_never_replaced(self):
        with self.db.connection() as conn:
            conn.execute("CREATE TABLE Folder_Profiles (notes TEXT)")
        with self.assertRaises(ValueError):
            save_profile(self.db, "A", ())
        with self.db.connection() as conn:
            conn.execute("DROP TABLE Folder_Profiles")
        profile = save_profile(self.db, "A", ())
        for raw in ('{', '{}', '["bad"]', '[["/a", "/x/../y"]]', '[["/a", "/b", "/c"]]'):
            with self.db.connection() as conn:
                conn.execute("UPDATE folder_profiles SET pairs=?", (raw,))
            with self.assertRaises(ValueError):
                profiles(self.db)
            with self.assertRaises(ValueError):
                save_profile(self.db, "B", ())
            with self.assertRaises(ValueError):
                delete_profile(self.db, profile)
            with self.db.connection() as conn:
                self.assertEqual(conn.execute("SELECT pairs FROM folder_profiles").fetchall(), [(raw,)])

    def test_trigger_and_custom_cascade_block_deletion(self):
        profile = save_profile(self.db, "Office", self.links)
        with self.db.connection() as conn:
            conn.execute("CREATE TRIGGER custom AFTER DELETE ON folder_profiles BEGIN DELETE FROM papers; END")
        with self.assertRaises(ValueError):
            delete_profile(self.db, profile)
        with self.db.connection() as conn:
            conn.execute("DROP TRIGGER custom")
            conn.execute("CREATE TABLE data(key TEXT REFERENCES folder_profiles(id) ON DELETE CASCADE)")
            conn.execute("INSERT INTO data VALUES (?)", (profile.id,))
        with self.assertRaises(ValueError):
            delete_profile(self.db, profile)
        with self.assertRaises(ValueError):
            save_profile(self.db, "Renamed", (), original=profile)
        self.assertEqual(profiles(self.db), (profile,))
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT key FROM data").fetchall(), [(profile.id,)])
