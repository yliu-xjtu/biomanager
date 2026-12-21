"""使用临时文献库和隔离的旧版配置目录验证研究方向。"""
import json
import os
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import QLockFile

from core.advanced_backup import export_backup, read_backup
from core.directions import Direction, DirectionStore, Student
from db.advanced import AdvancedStore
from db.backup import save_backup
from db.database import Database


class DirectionStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.root / "配置"
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.config)))
        self.path = self.config / "research_directions.json"
        self.store = DirectionStore()

    def test_library_keeps_the_full_roster_without_local_files(self):
        db = Database(str(self.root / "甲.db"))
        store = DirectionStore(db)
        group = store.add_direction("算法")
        first = store.add_student(group.id, "小林")
        second = store.add_student(group.id, "小陈", "master")
        store.edit_student(second.id, "degree", "phd")
        store.edit_student(second.id, "goal", "小规模实验")
        store.edit_student(second.id, "progress", "完成两组")
        store.reorder_student(second.id, -1)
        self.assertFalse(self.path.exists())
        student = Student(second.id, "小陈", "小规模实验", "完成两组", "phd")
        expected = (Direction(group.id, "算法", (student, first)),)
        self.assertEqual(DirectionStore(Database(db.db_path)).directions, expected)
        backup = self.root / "转移" / "备份.db"
        backup.parent.mkdir()
        save_backup(db, backup)
        self.assertEqual(DirectionStore(Database(str(backup))).directions, expected)
        other = DirectionStore(Database(str(self.root / "乙.db")))
        self.assertEqual(other.directions, ())
        other.add_direction("独立方向")
        self.assertEqual(DirectionStore(db).directions, expected)
        self.assertEqual(DirectionStore().directions, ())

    def test_stale_library_edits_and_failed_saves_keep_the_previous_snapshot(self):
        db = Database(str(self.root / "研究.db"))
        first = DirectionStore(db)
        group = first.add_direction("方向甲")
        stale = DirectionStore(Database(db.db_path))
        student = first.add_student(group.id, "小陈")
        with self.assertRaises(ValueError):
            stale.remove_direction(group.id)
        self.assertEqual(stale.directions, (group,))
        stale.reload()
        with patch("db.advanced.AdvancedStore.save", side_effect=OSError), self.assertRaises(OSError):
            stale.edit_student(student.id, "goal", "未提交")
        self.assertEqual(stale.directions, first.directions)
        self.assertEqual(DirectionStore(db).directions, first.directions)
        stale.edit_student(student.id, "goal", "已提交")
        self.assertEqual(DirectionStore(db).directions[0].students[0].goal, "已提交")
        self.assertFalse(self.path.exists())

    def test_graduate_keeps_data_in_both_backups_and_restores_in_place(self):
        db = Database(str(self.root / "group.db"))
        store = DirectionStore(db)
        group = store.add_direction("研究方向")
        senior = store.add_student(group.id, "大四同学", "undergrad")
        store.edit_student(senior.id, "goal", "毕业设计")
        store.edit_student(senior.id, "progress", "已答辩")
        store.edit_student(senior.id, "archived", True)
        with self.assertRaises(ValueError):
            store.remove_direction(group.id)
        expected = Student(senior.id, senior.name, "毕业设计", "已答辩", "undergrad", True)
        backup = self.root / "copy.db"
        save_backup(db, backup)
        self.assertEqual(DirectionStore(Database(str(backup))).directions[0].students, (expected,))
        target = self.root / "groups.json"
        export_backup(target, store=AdvancedStore(db))
        migrated = Database(str(self.root / "migrated.db"))
        advanced = AdvancedStore(migrated)
        advanced.replace(read_backup(target), expected=advanced.snapshot())
        self.assertEqual(DirectionStore(migrated).directions[0].students, (expected,))
        store.edit_student(senior.id, "archived", False)
        self.assertEqual(DirectionStore(db).directions[0].students,
                         (Student(senior.id, senior.name, "毕业设计", "已答辩", "undergrad"),))

    def test_only_visible_students_reorder_and_invalid_archive_flag_is_rejected(self):
        store = self.store
        group = store.add_direction("甲")
        a, b, c, d = [store.add_student(group.id, "同名").id for _ in range(4)]
        for student in (b, d):
            store.edit_student(student, "archived", True)
        store.reorder_student(c, -1)
        self.assertEqual([s.id for s in store.directions[0].students], [c, b, a, d])
        store.reorder_student(d, -1)
        store.reorder_student(d, -1)
        self.assertEqual([s.id for s in DirectionStore().directions[0].students], [c, d, a, b])
        data = json.loads(self.path.read_text(encoding="utf-8"))
        students = data["directions"][0]["students"]
        self.assertNotIn("archived", students[0])
        self.assertIs(students[1]["archived"], True)
        for bad in (0, 1, None, "false"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                store.edit_student(a, "archived", bad)
            students[1]["archived"] = bad
            self.path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "损坏"):
                store.reload()

    def test_directions_order_and_immutable_snapshots(self):
        self.assertEqual(self.store.directions, ())
        self.assertFalse(self.path.exists())
        a = self.store.add_direction("  方向甲  ")
        b = self.store.add_direction("方向乙")
        self.assertEqual(a.name, "方向甲")
        self.store.move_direction(a.id, -1)
        self.assertEqual(self.store.directions, (a, b))
        self.store.move_direction(b.id, -1)
        self.store.rename_direction(a.id, " 新方向 ")
        self.assertEqual(DirectionStore().directions, (b, Direction(a.id, "新方向")))
        with self.assertRaises(FrozenInstanceError):
            a.name = "改名"
        self.store.move_direction(b.id, 1)
        self.store.remove_direction(a.id)
        self.assertEqual(DirectionStore().directions, (b,))

    def test_edit_move_and_remove_same_name_students_by_id(self):
        a = self.store.add_direction("甲")
        b = self.store.add_direction("乙")
        first = self.store.add_student(a.id, "小明")
        second = self.store.add_student(a.id, " 小明 ")
        self.assertNotEqual(first.id, second.id)
        with self.assertRaises(FrozenInstanceError):
            second.goal = "改写"
        self.store.edit_student(second.id, "goal", "比较两种算法")
        self.store.edit_student(second.id, "progress", "已完成基线\n还缺一组实验")
        self.store.move_student(second.id, a.id)
        self.store.move_student(second.id, b.id)
        self.store.edit_student(second.id, "name", " 小红 ")
        expected = Student(second.id, "小红", "比较两种算法", "已完成基线\n还缺一组实验")
        self.assertEqual(DirectionStore().directions, (
            Direction(a.id, "甲", (first,)), Direction(b.id, "乙", (expected,))
        ))
        self.store.remove_student(first.id)
        self.store.remove_direction(a.id)
        self.store.edit_student(second.id, "progress", "")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data, {"directions": [{"id": b.id, "name": "乙", "students": [
            {"id": second.id, "name": "小红", "goal": expected.goal, "progress": ""}
        ]}]})
        self.assertEqual(set(self.config.iterdir()), {self.path})
        if os.name != "nt":
            self.assertEqual(self.path.stat().st_mode & 0o077, 0)

    def test_invalid_changes_do_not_touch_data(self):
        s = self.store
        a, b = s.add_direction("甲"), s.add_direction("乙")
        student = s.add_student(a.id, "小明")
        before, saved = s.directions, self.path.read_bytes()
        for method, args in (
            (s.add_direction, (" ",)), (s.add_direction, (" 乙 ",)),
            (s.rename_direction, (a.id, "乙")), (s.move_direction, (b.id, 2)),
            (s.remove_direction, (a.id,)), (s.add_student, (a.id, " ")),
            (s.edit_student, (student.id, "name", "")), (s.edit_student, (student.id, "id", "伪造")),
            (s.edit_student, (student.id, "progress", 50)), (s.move_student, (student.id, "不存在")),
            (s.edit_student, (student.id, "degree", "硕士")), (s.add_student, (a.id, "同名", "unknown")),
            (s.reorder_student, (student.id, 2)), (s.reorder_student, (student.id, True)),
            (s.reorder_student, ("不存在", 1)),
            (s.remove_student, ("不存在",)),
        ):
            with self.subTest(method=method.__name__, args=args), self.assertRaises(ValueError):
                method(*args)
        self.assertEqual(s.directions, before)
        self.assertEqual(self.path.read_bytes(), saved)

    def test_legacy_degree_reorder_and_transfer(self):
        self.config.mkdir()
        self.path.write_text(json.dumps({"directions": [{"id": "a", "name": "甲", "students": [
            {"id": "s", "name": "同名", "goal": "实验", "progress": "完成"}
        ]}]}), encoding="utf-8")
        old = self.path.read_bytes()
        store = DirectionStore()
        self.assertEqual(store.directions[0].students[0].degree, "")
        self.assertEqual(old, self.path.read_bytes())

        other = store.add_direction("乙")
        last = store.add_student("a", "同名", "phd")
        store.edit_student("s", "degree", "master")
        store.reorder_student("s", 1)
        store.reorder_student("s", 1)  # 越界不改动且不移入下一个方向
        expected = Student("s", "同名", "实验", "完成", "master")
        self.assertEqual(DirectionStore().directions[0].students, (last, expected))
        stale = DirectionStore()
        store.reorder_student("s", -1)
        self.assertEqual(DirectionStore().directions[0].students, (expected, last))
        with self.assertRaisesRegex(ValueError, "刷新"):
            stale.edit_student("s", "degree", "phd")
        store.move_student("s", other.id)
        self.assertEqual(DirectionStore().directions[1].students, (expected,))
        store.edit_student("s", "degree", "")
        self.assertEqual(DirectionStore().directions[1].students[0].degree, "")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data["directions"][0]["students"][0]["degree"] = None
        self.path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "损坏"):
            store.reload()

    def test_stale_window_must_reload_and_busy_lock_preserves_edits(self):
        a = self.store.add_direction("甲")
        stale = DirectionStore()
        student = self.store.add_student(a.id, "小明")
        with self.assertRaisesRegex(ValueError, "刷新"):
            stale.remove_direction(a.id)
        self.assertEqual(stale.directions, (a,))
        stale.reload()
        self.assertEqual(stale.directions, self.store.directions)
        lock = QLockFile(str(self.path) + ".lock")
        self.assertTrue(lock.tryLock(100))
        try:
            with self.assertRaisesRegex(ValueError, "稍后"):
                stale.remove_student(student.id)
        finally:
            lock.unlock()
        self.assertEqual(stale.directions, self.store.directions)
        self.assertEqual(DirectionStore().directions, self.store.directions)

    def test_failed_move_is_atomic(self):
        a, b = self.store.add_direction("甲"), self.store.add_direction("乙")
        student = self.store.add_student(a.id, "小明")
        before = self.store.directions
        with patch("core.settings.os.replace", side_effect=OSError), self.assertRaisesRegex(OSError, "无法保存"):
            self.store.move_student(student.id, b.id)
        self.assertEqual(self.store.directions, before)
        self.assertEqual(DirectionStore().directions, before)
        self.assertEqual(set(self.config.iterdir()), {self.path})

    def test_malformed_or_ambiguous_data_cannot_be_overwritten(self):
        a, b = self.store.add_direction("甲"), self.store.add_direction("乙")
        self.store.add_student(a.id, "小明")
        before = self.store.directions
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data["directions"][1]["students"] = data["directions"][0]["students"]
        for bad in ("{", "{}", json.dumps(data)):
            self.path.write_text(bad, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "损坏"):
                self.store.reload()
            with self.assertRaisesRegex(ValueError, "损坏"):
                self.store.remove_direction(b.id)
            self.assertEqual(self.store.directions, before)
            self.assertEqual(self.path.read_text(encoding="utf-8"), bad)

    @unittest.skipIf(os.name == "nt", "Windows 创建符号链接需要额外权限")
    def test_reject_symlink(self):
        original = self.root / "原件"
        original.write_text('{"directions":[]}', encoding="utf-8")
        self.config.mkdir()
        self.path.symlink_to(original)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            self.store.add_direction("甲")
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(original.read_text(encoding="utf-8"), '{"directions":[]}')
