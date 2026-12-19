"""常用项只保存路径。隔离配置目录，所有原件均为临时样例。"""
import json
import os
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import QLockFile

from core.favorites import Entry, Favorites


class FavoritesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.root / "配置"
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.config)))
        self.storage = self.config / "favorites.json"
        self.folder = self.root / "实验 室"
        self.folder.mkdir()
        self.a, self.b = self.folder / "甲.pdf", self.folder / "乙.data"
        for file in self.a, self.b:
            file.write_bytes(b"original")
        self.files = Favorites("files")
        self.folders = Favorites("folders")

    def test_wrong_type_missing_relative_and_duplicate_paths_are_counted(self):
        self.assertFalse(self.storage.exists())
        added, repeated, invalid = self.files.add(
            [str(self.a), self.folder, str(self.a), "relative", None, "", str(self.root / "missing"), self.b],
            group="  研究  ",
        )
        self.assertEqual((len(added), repeated, invalid), (2, 1, 5))
        self.assertEqual(added[0], Entry(added[0].id, self.a.name, str(self.a), "研究"))
        self.assertEqual(self.files.add([self.a, self.a]), ([], 2, 0))
        folders, repeated, invalid = self.folders.add([self.folder, self.a, str(self.folder) + os.sep])
        self.assertEqual((len(folders), repeated, invalid), (1, 1, 1))
        self.assertEqual(Favorites("folders").entries, folders)
        self.assertEqual(Favorites("files").entries, added)
        self.assertEqual(set(self.config.iterdir()), {self.storage})

    def test_entries_are_immutable_and_order_groups_and_edits_persist(self):
        added, _, _ = self.files.add([self.a, self.b])
        a, b = added
        with self.assertRaises(FrozenInstanceError):
            a.name = "改写"
        added.clear()
        self.files.entries.clear()
        self.assertEqual(self.files.entries, [a, b])
        self.files.move(a.id, 1)
        self.files.regroup((e.id for e in (a, b)), "已读")
        self.files.edit(a.id, name="甲（校对）", path=a.path, group="待归档")
        self.assertEqual(Favorites("files").entries, [
            Entry(b.id, b.name, b.path, "已读"), Entry(a.id, "甲（校对）", a.path, "待归档")
        ])
        self.files.remove([b.id, a.id])
        self.assertEqual(Favorites("files").entries, [])
        self.assertEqual(self.a.read_bytes(), b"original")
        self.assertEqual(self.b.read_bytes(), b"original")

    def test_missing_original_can_be_relabelled_or_relinked_but_not_duplicated(self):
        (a, b), _, _ = self.files.add([self.a, self.b])
        new = self.a.rename(self.folder / "移动.pdf")
        self.files.reload()
        self.assertEqual(self.files.entries[0], a)
        self.files.edit(a.id, name="待查", path=a.path, group="")
        before = self.storage.read_bytes()
        for target in (self.folder, self.b, str(self.folder / "不存在"), "relative"):
            with self.assertRaises(ValueError):
                self.files.edit(a.id, name="待查", path=target, group="")
        self.assertEqual(self.storage.read_bytes(), before)
        self.files.edit(a.id, name="已查", path=new, group="资料")
        self.assertEqual(self.files.entries, [Entry(a.id, "已查", str(new), "资料"), b])
        self.assertTrue(new.is_file())

    def test_stale_window_reload_and_store_conflict(self):
        old = Favorites("files")
        self.files.add([self.a])
        self.folders.add([self.folder])
        before = self.storage.read_bytes()
        with self.assertRaisesRegex(ValueError, "刷新"):
            old.add([self.b])
        self.assertFalse(old.entries)
        self.assertEqual(self.storage.read_bytes(), before)
        old.reload()
        old.add([self.b])
        self.files.reload()
        self.assertEqual(old.entries, self.files.entries)
        self.assertEqual(Favorites("folders").entries, self.folders.entries)
        with self.assertRaises(ValueError):
            old.remove(["missing", old.entries[0].id])
        self.assertEqual(Favorites("files").entries, self.files.entries)

    def test_write_failure_never_changes_memory_disk_or_originals(self):
        (a, b), _, _ = self.files.add([self.a, self.b])
        before = self.storage.read_bytes()
        with patch("core.settings.os.replace", side_effect=OSError), self.assertRaisesRegex(OSError, "无法保存"):
            self.files.move(a.id, 1)
        self.assertEqual(set(self.config.iterdir()), {self.storage})
        lock = QLockFile(str(self.storage) + ".lock")
        self.assertTrue(lock.tryLock(0))
        try:
            with self.assertRaisesRegex(ValueError, "稍后重试"):
                self.files.remove([b.id])
        finally:
            lock.unlock()
        self.assertEqual(self.storage.read_bytes(), before)
        self.assertEqual(self.files.entries, [a, b])
        self.assertTrue(self.b.is_file())

    def test_corruption_before_save_or_reload_never_overwrites_history(self):
        self.files.add([self.a])
        previous = self.files.entries
        duplicate = json.loads(self.storage.read_text(encoding="utf8"))["files"] * 2
        for broken in ("{", "[]", '{"files":42}', '{"files":[{}]}', json.dumps({"files": duplicate})):
            self.storage.write_text(broken, encoding="utf8")
            with self.assertRaisesRegex(ValueError, "损坏"):
                self.files.reload()
            with self.assertRaisesRegex(ValueError, "损坏"):
                self.files.add([self.b])
            self.assertEqual(self.storage.read_text(encoding="utf8"), broken)
            self.assertEqual(self.files.entries, previous)

    def test_noop_boundaries_and_invalid_input_do_not_write(self):
        (a, b), _, _ = self.files.add([self.a, self.b])
        with patch("core.settings._write_file", side_effect=AssertionError):
            self.files.move(a.id, -1)
            self.files.move(b.id, 1)
            self.files.regroup([a.id], "")
            self.files.add([self.a])
            self.files.remove([])
            with self.assertRaises(ValueError):
                self.files.move(a.id, 2)
            with self.assertRaises(ValueError):
                self.files.edit(a.id, name=" ", path=a.path, group="")
            with self.assertRaises(ValueError):
                Favorites("unknown")

    def test_symlink_spelling_is_preserved_and_removal_is_only_local(self):
        alias = self.root / "别名"
        try:
            alias.symlink_to(self.a)
        except (NotImplementedError, OSError):
            self.skipTest("此系统不允许创建符号链接")
        (first, link), _, _ = self.files.add([self.a, alias])
        self.assertEqual(link.path, str(alias))
        self.files.remove([link.id])
        self.assertEqual(Favorites("files").entries, [first])
        self.assertTrue(alias.is_symlink())
        self.assertTrue(self.a.is_file())
