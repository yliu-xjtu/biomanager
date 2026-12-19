"""合并必须以用户核对的两条记录为限，旧数据可从操作前快照恢复。"""

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.duplicates import find_duplicates, pair_for_ids
from core.merge import apply_merge, compare_papers, merged_fields
from db.backup import restore_backup, save_backup
from db.database import Database


def snapshot(path):
    with closing(sqlite3.connect(path)) as conn:
        return {name: list(conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid'))
                for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


class MergeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = Database(str(self.root / "文献.db"))
        self.a = self.db.upsert_paper(title="电网稳定性分析", year=2025, authors="陈甲", volume="7",
                                      doi="10.1234/ab", venue="甲刊", confidence=70)
        self.b = self.db.upsert_paper(title="电网 稳定性分析", year=2025, authors="陈乙", volume=" ",
                                      venue="乙刊", source="manual", confidence=100)

    def compare(self):
        with self.db.connection() as conn:
            pair = pair_for_ids(conn, self.a, self.b)
        return compare_papers(self.db, pair)

    def attach(self, name, *papers):
        content = name.encode()
        (self.root / name).write_bytes(content)
        fid = self.db.upsert_pdf_file(name, sha256(content).hexdigest(), len(content), 1, "success")
        self.db.save_fulltext(fid, f"全文 {name}")
        for pid in papers:
            self.db.link_paper_pdf(pid, fid)
        return fid

    def assert_rejected(self, comparison, keep, choices):
        before = snapshot(self.db.db_path)
        with self.assertRaises(ValueError):
            apply_merge(self.db, comparison, keep, choices)
        self.assertEqual(snapshot(self.db.db_path), before)
        self.assertFalse(list(self.root.glob("*_before_merge_*.db")))

    def test_preview_and_per_field_choices_keep_primary_identity(self):
        self.db.update_paper(self.a, notes="左侧批注", impact_factor=4.0, abstract="原摘要")
        self.db.update_paper(self.b, notes="右侧批注", impact_factor=0)
        with self.db.connection() as conn:
            conn.execute("UPDATE papers SET created_at=123, sort_order=8 WHERE id=?", (self.b,))
        before = snapshot(self.db.db_path)
        comparison = self.compare()
        self.assertEqual(set(comparison.conflicts), {"title", "authors", "venue", "impact_factor"})
        choices = {"authors": self.a, "venue": self.b}
        fields = merged_fields(comparison, self.b, choices)
        self.assertEqual((fields["title"], fields["authors"], fields["venue"]), ("电网 稳定性分析", "陈甲", "乙刊"))
        self.assertEqual((fields["doi"], fields["volume"], fields["abstract"]), ("10.1234/ab", "7", "原摘要"))
        self.assertEqual(fields["impact_factor"], 0)
        self.assertLess(fields["notes"].index("右侧批注"), fields["notes"].index("左侧批注"))
        self.assertEqual(snapshot(self.db.db_path), before)
        self.assertFalse(list(self.root.glob("*_before_merge_*.db")))
        apply_merge(self.db, comparison, self.b, choices)
        self.assertIsNone(self.db.get_paper_by_id(self.a))
        kept = self.db.get_paper_by_id(self.b)
        self.assertEqual({k: kept[k] for k in fields}, fields)
        self.assertEqual((kept["created_at"], kept["sort_order"], kept["source"], kept["confidence"]),
                         (123, 8, "manual", 100))

    def test_tag_and_file_union_preserves_shared_files_fulltext_and_restores_from_backup(self):
        with self.db.connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        other = self.db.upsert_paper(title="第三条")
        self.db.set_paper_tags(self.a, ["共同", "甲"])
        self.db.set_paper_tags(self.b, ["共同", "乙"])
        one = self.attach("一.pdf", self.a)
        shared = self.attach("共同.pdf", self.a, self.b)
        two = self.attach("二.pdf", self.b, other)
        before = snapshot(self.db.db_path)
        comparison = self.compare()
        self.assertEqual(len(comparison.files), 3)
        self.assertEqual(len(comparison.tags), 3)
        backup = apply_merge(self.db, comparison, self.a, {})
        after = snapshot(self.db.db_path)
        self.assertEqual(set(after["paper_files"]), {(self.a, one), (self.a, shared), (self.a, two), (other, two)})
        self.assertEqual({tag["name"] for tag in self.db.get_paper_tags(self.a)}, {"共同", "甲", "乙"})
        for table in ("pdf_files", "pdf_fulltext", "tags"):
            self.assertEqual(after[table], before[table])
        for name in ("一.pdf", "二.pdf", "共同.pdf"):
            self.assertEqual((self.root / name).read_bytes(), name.encode())
        self.assertEqual(snapshot(backup), before)
        rollback = restore_backup(self.db, backup)
        self.assertEqual(snapshot(self.db.db_path), before)
        self.assertEqual(snapshot(rollback), after)

    def test_only_reviewed_pair_of_legacy_dois_is_merged(self):
        with self.db.connection() as conn:
            conn.execute("UPDATE papers SET notes='共同笔记', title=NULL, year=NULL, authors=NULL")
            conn.execute("UPDATE papers SET doi='https://doi.org/10.1234/AB' WHERE id=?", (self.a,))
            conn.execute("UPDATE papers SET doi=' DOI: 10.1234/ab ' WHERE id=?", (self.b,))
            # 第三条正好占用规范化后的 DOI，第一轮合并不得覆盖它。
            other = conn.execute("INSERT INTO papers(doi) VALUES ('10.1234/ab')").lastrowid
        untouched = self.db.get_paper_by_id(other)
        self.assertEqual(len(find_duplicates(self.db)), 3)
        apply_merge(self.db, self.compare(), self.b, {})
        self.assertEqual(self.db.get_paper_by_id(other), untouched)
        self.assertEqual(self.db.get_paper_by_id(self.b)["notes"], "共同笔记")
        comparison = compare_papers(self.db, find_duplicates(self.db)[0])
        apply_merge(self.db, comparison, self.b, {})
        self.assertEqual(self.db.get_paper_by_id(self.b)["notes"], "共同笔记")
        imported = self.db.upsert_paper(doi="10.1234/AB", title="再次导入", preserve_existing=True)
        self.assertEqual(imported, self.b)
        self.assertEqual(self.db.get_paper_by_doi("10.1234/ab"), self.db.get_paper_by_id(self.b))
        self.assertFalse(find_duplicates(self.db))

    def test_distinct_dois_block_merge_even_with_shared_file(self):
        self.attach("共用.pdf", self.a, self.b)
        self.db.update_paper(self.b, doi="10.1234/cd")
        comparison = self.compare()
        with self.assertRaises(ValueError):
            merged_fields(comparison, self.a, {})
        self.assert_rejected(comparison, self.a, {})

    def test_invalid_targets_and_field_choices(self):
        comparison = self.compare()
        pair = comparison.pair
        with self.assertRaises(ValueError):
            compare_papers(self.db, replace(pair, right=pair.left))
        for keep, choices in [(999, {}), (self.a, {"authors": 999}), (self.b, {"id": self.a}),
                              (self.a, {"notes": self.b}), (self.b, {"year": self.a})]:
            with self.subTest(keep=keep, choices=choices):
                self.assert_rejected(comparison, keep, choices)

    def test_stale_record_or_links_are_not_merged(self):
        candidate, = find_duplicates(self.db)
        self.db.update_paper(self.a, notes="检索后补充")
        with self.assertRaises(ValueError):
            compare_papers(self.db, candidate)
        for change in (lambda: self.db.update_paper(self.b, title="电网稳定性分析"),
                       lambda: self.db.set_paper_tags(self.a, ["刚刚添加"]),
                       lambda: self.attach("新增.pdf", self.b),
                       lambda: self.db.update_pdf_path("新增.pdf", "更名.pdf"),
                       lambda: self.db.delete_paper(self.b)):
            comparison = self.compare()
            change()
            self.assert_rejected(comparison, self.a, {})

    def test_identical_data_in_another_library_is_not_authorized(self):
        comparison = self.compare()
        target = self.root / "副本.db"
        save_backup(self.db, target)
        self.db = Database(str(target))
        self.assert_rejected(comparison, self.b, {})

    def test_moved_library_is_not_recreated_by_review_or_confirmation(self):
        comparison = self.compare()
        live = Path(self.db.db_path)
        live.rename(self.root / "moved.db")
        with self.assertRaises(FileNotFoundError):
            compare_papers(self.db, comparison.pair)
        with self.assertRaises(FileNotFoundError):
            apply_merge(self.db, comparison, self.a, {})
        self.assertFalse(live.exists())

    def test_backup_failure_aborts_before_writes_and_removes_partial_file(self):
        before = snapshot(self.db.db_path)

        def fail_backup(db, destination):
            # 复核、备份和合并期间不允许其他连接取得写锁。
            with closing(sqlite3.connect(db.db_path, timeout=0)) as writer:
                with self.assertRaises(sqlite3.OperationalError):
                    writer.execute("BEGIN IMMEDIATE")
            destination.write_bytes(b"partial")
            raise OSError("disk full")

        with patch("db.maintenance.save_backup", side_effect=fail_backup):
            with self.assertRaises(OSError):
                apply_merge(self.db, self.compare(), self.b, {})
        self.assertEqual(snapshot(self.db.db_path), before)
        self.assertFalse(list(self.root.glob("*_before_merge_*.db")))

    def test_failure_after_link_transfer_and_deletion_rolls_back_everything(self):
        self.attach("附件.pdf", self.b)
        self.db.set_paper_tags(self.b, ["待保留"])
        before = snapshot(self.db.db_path)
        comparison = self.compare()
        original_connect = self.db.get_connection

        def fail_final_update():
            conn = original_connect()
            conn.set_authorizer(lambda op, table, *_: sqlite3.SQLITE_DENY
                                if op == sqlite3.SQLITE_UPDATE and table == "papers" else sqlite3.SQLITE_OK)
            return conn

        with patch.object(self.db, "get_connection", side_effect=fail_final_update):
            with self.assertRaises(sqlite3.DatabaseError):
                apply_merge(self.db, comparison, self.a, {})
        self.assertEqual(snapshot(self.db.db_path), before)
        backup, = self.root.glob("*_before_merge_*.db")
        self.assertEqual(snapshot(backup), before)

    def test_unrelated_orphans_kept_but_broken_target_links_block_merge(self):
        with self.db.connection() as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("INSERT INTO paper_files VALUES (0, 999)")
            conn.execute("INSERT INTO paper_tags VALUES (?, 999)", (self.b,))
        before = snapshot(self.db.db_path)
        with self.assertRaises(ValueError):
            self.compare()
        self.assertEqual(snapshot(self.db.db_path), before)
        with self.db.connection() as conn:
            conn.execute("DELETE FROM paper_tags WHERE paper_id=?", (self.b,))
        apply_merge(self.db, self.compare(), self.a, {})
        self.assertEqual(snapshot(self.db.db_path)["paper_files"], [(0, 999)])

    def test_custom_cascades_cannot_silently_delete_user_data(self):
        comparison = self.compare()
        with self.db.connection() as conn:
            conn.execute("CREATE TABLE annotations(paper_id REFERENCES papers(id) ON DELETE CASCADE, note TEXT)")
            conn.execute("INSERT INTO annotations VALUES (?, '外部标注')", (self.b,))
        self.assert_rejected(comparison, self.a, {})

    def test_custom_fields_are_not_discarded_on_merge(self):
        with self.db.connection() as conn:
            conn.execute("ALTER TABLE papers ADD COLUMN review_notes TEXT")
            conn.execute("UPDATE papers SET review_notes='外部评审笔记' WHERE id=?", (self.b,))
        self.assert_rejected(self.compare(), self.a, {})

    def test_legacy_unique_policy_cannot_replace_a_third_record_or_skip_an_update(self):
        with self.db.connection() as conn:
            schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='papers'").fetchone()[0]
        for policy in ("REPLACE", "IGNORE"):
            with self.subTest(policy=policy):
                with self.db.connection() as conn:
                    conn.execute("DROP TABLE papers")
                    conn.execute(schema.rsplit(")", 1)[0] + f", UNIQUE(title, year) ON CONFLICT {policy})")
                    conn.executemany("INSERT INTO papers(id, title, year, doi, notes) VALUES (?,?,?,?,?)", [
                        (self.a, "甲", 2020, "10.1234/abc", "第一条"),
                        (self.b, "乙", 2021, "doi:10.1234/abc", "第二条"),
                        (3, "乙", 2020, "10.2345/other", "无关笔记"),
                    ])
                # 保留甲的年份并采用乙的标题，会碰到第三条记录的复合唯一键。
                before = snapshot(self.db.db_path)
                comparison = self.compare()
                with self.assertRaises((ValueError, sqlite3.IntegrityError)):
                    apply_merge(self.db, comparison, self.a, {"title": self.b})
                self.assertEqual(snapshot(self.db.db_path), before)
