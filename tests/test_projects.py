"""在独立临时文献库中验证可选台账、并发编辑和备份恢复。"""
import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from db.backup import reset_database, restore_backup, save_backup
from db.batch_tags import apply_tags, prepare_tags
from db.database import Database
from db.projects import Project, ProjectStore, Task


class ProjectStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "课题目录 #1.db"
        self.db = Database(str(self.path))
        self.store = ProjectStore(self.db)

    def pair(self):
        project = self.store.save_project(Project(name="研究", number="001", tag="年度项目",
                                                 folder=str(self.root), notes="内部备注\n仅供测试"))
        task = self.store.save_task(Task(project_id=project.id, title="进度报告", due="2028-02-29", owner="李甲"))
        return project, task

    def test_browsing_and_rejected_first_save_do_not_create_tables(self):
        previous = self.path.read_bytes()
        self.assertEqual(self.store.snapshot(), ([], []))
        self.assertEqual(self.path.read_bytes(), previous)
        with self.assertRaisesRegex(ValueError, "请选择"):
            self.store.save_task(Task(project_id="无", title="提交材料"))
        with self.db.connection() as conn:
            self.assertFalse(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name IN ('research_projects', 'project_tasks')"
            ).fetchone())
        self.pair()

    def test_trim_edit_and_reopen_preserve_path_and_unlinked_projects(self):
        path = str(self.root / "未连接的磁盘" / "资料 ")
        p = self.store.save_project(Project(name=" 计划 ", number=" A-1 ", folder=path, notes=" 第一行\n第二行 "))
        self.assertTrue(p.id)
        self.assertEqual(p, Project(id=p.id, name="计划", number="A-1", folder=path, notes="第一行\n第二行"))
        other = self.store.save_project(Project(name="写作"))
        task = self.store.save_task(Task(project_id=p.id, title=" 提交 ", owner=" 李甲 "))
        self.assertEqual((task.title, task.owner, task.due, task.completed), ("提交", "李甲", "", ""))
        complete = self.store.save_task(replace(task, completed="2027-08-01", project_id=other.id), task)
        edited = self.store.save_project(replace(p, number="A-2", tag=" 重点 "), p)
        self.assertEqual(edited.tag, "重点")
        again = ProjectStore(Database(str(self.path)))
        self.assertEqual(again.snapshot(), ([edited, other], [complete]))
        again.remove_task(complete)
        self.assertEqual(self.store.snapshot(), ([edited, other], []))

    def test_duplicate_names_and_labels_or_invalid_dates_cannot_change_records(self):
        p, t = self.pair()
        other = self.store.save_project(Project(name="新课题"))
        for changes in ({"name": " 研究 "}, {"tag": " 年度项目 "}, {"name": " "}, {"folder": "./相对目录"},
                        {"folder": str(self.root) + "\0"}, {"notes": "\0"}, {"archived": 2},
                        *({"tag": x} for x in ("一;二", "一；二", "一\n二", "一\t二", "一\u200b二"))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.save_project(replace(other, **changes), other)
        for changes in ({"title": "  "}, {"due": "2023-02-29"}, {"completed": "20270202"},
                        {"due": "2024-13-01"}, {"due": "9999-12-31"}, {"due": "明天"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.save_task(replace(t, **changes), t)
        self.assertEqual(self.store.snapshot(), ([p, other], [t]))

    def test_stale_data_or_delete_detected_while_unrelated_edits_are_allowed(self):
        p, t = self.pair()
        peer = ProjectStore(self.db)
        changed = peer.save_project(replace(p, number="002"), p)
        done = self.store.save_task(replace(t, completed="2028-03-01"), t)
        with self.assertRaisesRegex(ValueError, "刷新"):
            peer.remove_task(t)
        with self.assertRaisesRegex(ValueError, "刷新"):
            self.store.save_project(replace(p, name="覆盖"), p)
        with self.assertRaisesRegex(ValueError, "刷新"):
            peer.save_task(replace(t, owner="另一人"), t)
        self.assertEqual(self.store.snapshot(), ([changed], [done]))
        self.store.remove_task(done)
        with self.assertRaisesRegex(ValueError, "刷新"):
            peer.save_task(done, done)
        with self.assertRaises(ValueError):
            peer.save_task(done)
        self.assertEqual(peer.snapshot(), ([changed], []))

    def test_archived_project_tasks_locked_until_reopened(self):
        p, t = self.pair()
        other = self.store.save_project(Project(name="其他"))
        fresh = self.store.save_task(Task(project_id=other.id, title="收集证明"))
        archived = ProjectStore(self.db).save_project(replace(p, archived=True), p)
        with self.assertRaisesRegex(ValueError, "归档"):
            self.store.save_task(Task(project_id=p.id, title="新任务"))
        with self.assertRaisesRegex(ValueError, "归档"):
            self.store.save_task(replace(t, completed="2028-03-01"), t)
        with self.assertRaisesRegex(ValueError, "归档"):
            self.store.save_task(replace(t, project_id=other.id), t)
        with self.assertRaisesRegex(ValueError, "归档"):
            self.store.save_task(replace(fresh, project_id=p.id), fresh)
        with self.assertRaisesRegex(ValueError, "归档"):
            self.store.remove_task(t)
        self.assertEqual(self.store.snapshot(), ([archived, other], [t, fresh]))
        self.store.save_project(p, archived)
        self.store.remove_task(t)
        self.assertEqual(self.store.snapshot(), ([p, other], [fresh]))

    def test_add_tasks_skips_existing_and_batch_duplicates_but_not_history_or_other_projects(self):
        p, t = self.pair()
        other = self.store.save_project(Project(name="其他"))
        prior = self.store.save_task(Task(project_id=p.id, title="例会", completed="2028-02-28"))
        elsewhere = self.store.save_task(Task(project_id=other.id, title="归档"))
        first = Task(project_id=p.id, title=" 例会 ", notes="第一次")
        existing = replace(t, id="", owner=" 李甲 ", due=" 2028-02-29 ", notes="不能覆盖旧待办")
        batch = [existing, first, replace(first, title="例会", notes="第二次"), replace(existing, owner="李乙"),
                 replace(existing, due=""), Task(project_id=p.id, title="归档")]
        added = self.store.add_tasks(p, batch)
        self.assertEqual([(r.title, r.owner, r.due) for r in added], [
            ("例会", "", ""), ("进度报告", "李乙", t.due), ("进度报告", "李甲", ""), ("归档", "", "")])
        self.assertEqual(added[0].notes, "第一次")
        self.assertEqual(len({r.id for r in added if r.id}), 4)
        self.assertEqual(ProjectStore(self.db).add_tasks(p, batch), [])
        self.assertEqual(self.store.snapshot(), ([p, other], [t, prior, elsewhere, *added]))

    def test_add_tasks_rejects_invalid_batch_stale_or_archived_project(self):
        p, t = self.pair()
        other = self.store.save_project(Project(name="其他"))
        fresh = Task(project_id=p.id, title="检查项目材料")
        for bad in (replace(fresh, title=" "), replace(fresh, due="2027-02-29"), t,
                    replace(fresh, project_id=other.id), replace(fresh, completed="2028-02-28")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.store.add_tasks(p, [fresh, bad])
        renamed = ProjectStore(self.db).save_project(replace(p, name="名称变更"), p)
        with self.assertRaisesRegex(ValueError, "刷新"):
            self.store.add_tasks(p, [fresh])
        archived = self.store.save_project(replace(renamed, archived=True), renamed)
        with self.assertRaisesRegex(ValueError, "归档"):
            self.store.add_tasks(archived, [fresh])
        self.assertEqual(self.store.snapshot(), ([archived, other], [t]))

    def test_add_tasks_rolls_back_first_row_if_second_insert_fails(self):
        p, t = self.pair()
        batch = [Task(project_id=p.id, title=name) for name in ("摘要", "全文")]
        with patch("db.projects.uuid4", return_value=uuid4()), self.assertRaises(sqlite3.IntegrityError):
            self.store.add_tasks(p, batch)
        self.assertEqual(self.store.snapshot(), ([p], [t]))

    def test_batch_tagging_and_project_link_do_not_modify_each_other(self):
        rid = self.db.upsert_paper(title="例文")
        p, t = self.pair()
        self.assertFalse(self.db.get_all_tags())
        selection = prepare_tags(self.db, 0, self.db.get_all_papers())
        apply_tags(self.db, selection, [p.tag])
        self.assertEqual(self.store.snapshot(), ([p], [t]))
        self.store.save_project(replace(p, tag="其他"), p)
        self.assertEqual(self.db.tag_members("paper"), {p.tag: {rid}})

    def test_database_switch_or_file_replacement_rejects_stale_actions(self):
        _, t = self.pair()
        other = Database(str(self.root / "other.db"))
        self.db.db_path = other.db_path
        with self.assertRaises(ValueError):
            self.store.snapshot()
        with self.assertRaises(ValueError):
            self.store.remove_task(t)
        self.db.db_path = str(self.path)
        Path(other.db_path).replace(self.path)
        with self.assertRaises(ValueError):
            self.store.save_project(Project(name="新建"))
        self.assertEqual(ProjectStore(self.db).snapshot(), ([], []))

    def test_restore_and_rebuild_include_records_and_invalidate_previous_store(self):
        p, t = self.pair()
        p = self.store.save_project(replace(p, short_name="年度 A", extra_folders=(str(self.root / "补充资料"),)), p)
        for extension in (".db", ".sql"):
            path = self.root / ("backup" + extension)
            save_backup(self.db, path)
            self.store.remove_task(t)
            restore_backup(self.db, path)
            with self.assertRaisesRegex(ValueError, "刷新"):
                self.store.remove_task(t)
            self.store = ProjectStore(self.db)
            self.assertEqual(self.store.snapshot(), ([p], [t]))
        previous = reset_database(self.db)
        with self.assertRaises(ValueError):
            self.store.save_project(Project(name="不应写入新库"))
        self.assertEqual(ProjectStore(self.db).snapshot(), ([], []))
        restore_backup(self.db, previous)
        self.assertEqual(ProjectStore(self.db).snapshot(), ([p], [t]))

    def test_optional_short_name_is_validated_and_does_not_change_name_or_tag(self):
        p, t = self.pair()
        with self.db.connection() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='project_short_names'").fetchone())
        self.assertEqual(p.display_name, p.name)
        peer = ProjectStore(self.db)
        named = self.store.save_project(replace(p, short_name="   A  项目   "), p)
        self.assertEqual(named, replace(p, short_name="A  项目"))
        self.assertEqual(named.display_name, named.short_name)
        self.assertEqual(peer.snapshot(), ([named], [t]))
        with self.assertRaisesRegex(ValueError, "刷新"):
            peer.save_project(replace(p, name="过期编辑"), p)
        with self.assertRaisesRegex(ValueError, "刷新"):
            peer.add_tasks(p, [Task(project_id=p.id, title="过期任务")])
        for value in ("换\n行", "NUL\0", 3):
            with self.subTest(value=value), self.assertRaises(ValueError):
                peer.save_project(replace(named, short_name=value), named)
        archived = peer.save_project(replace(named, archived=True), named)
        self.assertEqual(self.store.snapshot(), ([archived], [t]))
        self.assertEqual(archived.short_name, named.short_name)
        self.store.save_project(replace(archived, archived=False, short_name=" "), archived)
        self.assertEqual(peer.snapshot(), ([p], [t]))

    def test_incompatible_short_name_schema_prevents_overwriting_project(self):
        p, _ = self.pair()
        with self.db.connection() as conn:
            conn.execute("CREATE TABLE project_short_names (project_id TEXT, custom TEXT)")
        current = ProjectStore(self.db)
        with self.assertRaisesRegex(ValueError, "结构"):
            current.snapshot()
        with self.assertRaisesRegex(ValueError, "结构"):
            current.save_project(replace(p, name="覆盖", short_name="简"), p)
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT name FROM research_projects").fetchone()[0], p.name)

    def test_optional_folders_are_unique_ordered_and_protected_against_stale_edits(self):
        p, t = self.pair()
        with self.db.connection() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='project_extra_folders'").fetchone())
        for paths in (("",), ("relative",), ("/ab\0cd",), (p.folder,), ("/data", "/data/"),
                      (r"D:\Report", "d:/report/"), (None,), "wrong"):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                self.store.save_project(replace(p, extra_folders=paths), p)
        peer = ProjectStore(self.db)
        paths = (str(self.root / "材料,年度"), r"E:\Work\Review", "/home/team/Notes")
        linked = self.store.save_project(replace(p, extra_folders=paths), p)
        self.assertEqual(linked.folders, (p.folder, *paths))
        self.assertEqual(peer.snapshot(), ([linked], [t]))
        with self.assertRaisesRegex(ValueError, "刷新"):
            peer.save_project(replace(p, notes="stale"), p)
        with self.assertRaisesRegex(ValueError, "刷新"):
            peer.add_tasks(p, [Task(project_id=p.id, title="stale")])
        reordered = peer.save_project(replace(linked, extra_folders=paths[::-1], archived=True), linked)
        self.assertEqual(self.store.snapshot(), ([reordered], [t]))
        self.store.save_project(p, reordered)
        self.assertEqual(ProjectStore(self.db).snapshot(), ([p], [t]))

    def test_extra_folder_failure_rolls_back_all_changes_and_invalid_data_cannot_be_overwritten(self):
        p, t = self.pair()
        changed = replace(p, name="编辑", short_name="别称", extra_folders=(str(self.root / "more"),))
        with patch("db.projects.json.dumps", side_effect=ValueError), self.assertRaises(ValueError):
            self.store.save_project(changed, p)
        self.assertEqual(self.store.snapshot(), ([p], [t]))
        self.store.save_project(changed, p)
        for raw in ("[", '["../bad"]', '["biomanager-sync:/../bad"]', '["/etc", null]', '{}'):
            with self.db.connection() as conn:
                conn.execute("UPDATE project_extra_folders SET folders=?", (raw,))
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.store.snapshot()
            with self.assertRaises(ValueError):
                self.store.save_project(p, changed)

    def test_custom_relations_cannot_cascade_on_task_delete(self):
        p, t = self.pair()
        with self.db.connection() as conn:
            conn.execute("CREATE TABLE custom(task TEXT REFERENCES project_tasks(id) ON DELETE CASCADE)")
            conn.execute("INSERT INTO custom VALUES(?)", (t.id,))
        store = ProjectStore(self.db)
        with self.assertRaisesRegex(ValueError, "关联"):
            store.remove_task(t)
        self.assertEqual(store.snapshot(), ([p], [t]))
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT task FROM custom").fetchone(), (t.id,))

    def test_snapshot_checks_dates_folders_and_missing_projects(self):
        project, task = self.pair()
        moved = self.store.save_project(replace(project, folder=r"D:\整理\项目"), project)
        self.assertEqual(self.store.snapshot(), ([moved], [task]))
        for table, column, bad, good in (
            ("project_tasks", "due", "2028-02-30", task.due),
            ("project_tasks", "completed", "20280301", task.completed),
            ("project_tasks", "project_id", "missing", task.project_id),
            ("research_projects", "folder", "../未授权", moved.folder),
            ("research_projects", "folder", "/abc\0def", moved.folder),
        ):
            with self.subTest(column=column, bad=bad):
                with self.db.connection() as conn:
                    conn.execute("PRAGMA foreign_keys = OFF")
                    conn.execute(f"UPDATE {table} SET {column} = ?", (bad,))
                with self.assertRaises(ValueError):
                    self.store.snapshot()
                with self.db.connection() as conn:
                    conn.execute(f"UPDATE {table} SET {column} = ?", (good,))
                self.assertEqual(self.store.snapshot(), ([moved], [task]))
