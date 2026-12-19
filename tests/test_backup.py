from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from db.backup import reset_database, restore_backup, save_backup
from db.database import Database


def snapshot(path):
    with closing(sqlite3.connect(path)) as conn:
        return {name: sorted(conn.execute(f"SELECT * FROM {name}"))
                for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


class BackupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = db = Database(str(self.root / "文献.db"))
        paper = db.upsert_paper(title="论文 'A'\n下一行", doi="10.1234/sample")
        db.update_paper(paper, notes=";\n-- notes\n'引号'")
        db.set_paper_tags(paper, ["论文"])
        fid = db.upsert_pdf_file("会议/a.pdf", "abc", 7, 7, parse_status="success")
        db.link_paper_pdf(paper, fid)
        db.save_fulltext(fid, "全文")
        db.upsert_journal_impact_factor("Example Journal", 4.1)
        db.set_patent_tags(db.upsert_patent(title="专利"), ["授权"])
        db.set_software_tags(db.upsert_software(software_name="软著"), ["登记"])

    def test_roundtrip_all_tables_indexes_and_rollback_snapshot(self):
        expected = snapshot(self.db.db_path)
        for ext in [".db", ".sql"]:
            with self.subTest(ext=ext):
                path = self.root / ("备份" + ext)
                save_backup(self.db, path)
                self.db.upsert_paper(title="新建")
                before_restore = snapshot(self.db.db_path)
                rollback = restore_backup(self.db, path)
                self.assertEqual(snapshot(self.db.db_path), expected)
                self.assertEqual(snapshot(rollback), before_restore)
                with self.db.connection() as conn:
                    self.assertFalse(list(conn.execute("PRAGMA foreign_key_check")))
                    self.assertTrue(conn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_papers_title'").fetchone())

    def test_latest_committed_wal_data_is_in_backup(self):
        with self.db.connection() as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("UPDATE papers SET notes='已提交'")
            writer.commit()
            writer.execute("UPDATE papers SET notes='未提交'")
            target = self.root / "wal.db"
            save_backup(self.db, target)
            self.assertEqual(Database(str(target)).get_paper_by_id(1)["notes"], "已提交")
            writer.rollback()

    def test_sql_preserves_line_endings_inside_text(self):
        self.db.update_paper(1, notes="注释\r\n第二行\r第三行\n第四行\r\r\n")
        self.db.save_fulltext(1, "正文\r\n-- 数据: 不是表名\r末尾")
        expected = snapshot(self.db.db_path)
        path = self.root / "mixed.sql"
        save_backup(self.db, path)
        raw = path.read_bytes()
        for content in (raw, b"\xef\xbb\xbf" + raw.replace(b"\n", b"\r\n", 1)):
            with self.subTest(header=content.splitlines()[0]):
                path.write_bytes(content)
                reset_database(self.db)
                restore_backup(self.db, path)
                self.assertEqual(snapshot(self.db.db_path), expected)

    def test_legacy_sql_missing_auxiliary_ddl_and_duplicate_sequences(self):
        # The old exporter emitted only seven CREATE TABLE statements, then named-column INSERTs.
        names = ["papers", "pdf_files", "paper_files", "patents", "softwares", "tags", "paper_tags"]
        path = self.root / "legacy.sql"
        self.db.update_paper(1, notes="第一行\r\n第二行\r第三行\n末尾")
        with self.db.connection() as conn, path.open("w", encoding="utf-8", newline="\n") as out:
            print("-- 数据库备份", file=out)
            for name in names:
                sql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
                print(f"-- 表: {name}\n{sql};\n", file=out)
            for name, rows in sorted(snapshot(self.db.db_path).items()):
                if not rows:
                    continue
                print(f"-- 数据: {name}", file=out)
                columns = ", ".join(r[1] for r in conn.execute(f"PRAGMA table_info({name})"))
                for row in rows:
                    values = ", ".join(conn.execute("SELECT quote(?)", (v,)).fetchone()[0] for v in row)
                    print(f"INSERT INTO {name} ({columns}) VALUES ({values});", file=out)
        expected = snapshot(self.db.db_path)
        raw = path.read_bytes()
        for newline in (b"\n", b"\r\n"):
            with self.subTest(newline=newline):
                # Simulate the legacy exporter's platform-dependent text mode.
                path.write_bytes(raw.replace(b"\n", newline))
                reset_database(self.db)
                restore_backup(self.db, path)
                self.assertEqual(snapshot(self.db.db_path), expected)

    def test_invalid_truncated_or_unrelated_backup_does_not_modify_database(self):
        before = snapshot(self.db.db_path)
        invalid = self.root / "invalid.sql"
        save_backup(self.db, invalid)
        for text in ["", "DROP TABLE papers;", invalid.read_text(encoding="utf-8").split("COMMIT;")[0],
                     "-- BioManager SQL backup v1\nBEGIN; ATTACH 'invalid' AS other; COMMIT;"]:
            invalid.write_text(text, encoding="utf-8")
            with self.assertRaises((ValueError, sqlite3.DatabaseError)):
                restore_backup(self.db, invalid)
            self.assertEqual(snapshot(self.db.db_path), before)
        other = self.root / "other.db"
        with closing(sqlite3.connect(other)) as conn:
            conn.execute("CREATE TABLE unrelated(value)")
        with self.assertRaises(ValueError):
            restore_backup(self.db, other)
        other.write_bytes(b"damaged")
        with self.assertRaises(sqlite3.DatabaseError):
            restore_backup(self.db, other)
        self.assertEqual(snapshot(self.db.db_path), before)
        self.assertFalse(list(self.root.glob("*_before_restore_*.db")))

    def test_failed_snapshot_blocks_reset_and_restore(self):
        target = self.root / "empty.db"
        Database(str(target))
        before = snapshot(self.db.db_path)
        with patch("db.backup.save_backup", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                reset_database(self.db)
            with self.assertRaises(OSError):
                restore_backup(self.db, target)
        self.assertEqual(snapshot(self.db.db_path), before)
        previous = reset_database(self.db)
        self.assertFalse(self.db.get_all_papers())
        restore_backup(self.db, previous)
        self.assertEqual(snapshot(self.db.db_path), before)

    def test_legacy_orphan_cleanup_is_optional_and_staged(self):
        path = self.root / "old.db"
        save_backup(self.db, path)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("INSERT INTO paper_tags(paper_id, tag_id) VALUES (999, 1)")
            conn.commit()
        before = snapshot(self.db.db_path)
        with self.assertRaises(ValueError):
            restore_backup(self.db, path)
        self.assertEqual(snapshot(self.db.db_path), before)
        restore_backup(self.db, path, confirm_cleanup=lambda count: count == 1)
        self.assertEqual(snapshot(self.db.db_path), before)
        self.assertIn((999, 1), snapshot(path)["paper_tags"])

    def test_backups_do_not_overwrite_source_or_truncate_fields(self):
        for action in [save_backup, restore_backup]:
            with self.assertRaises(ValueError):
                action(self.db, self.db.db_path)
        self.db.update_paper(1, notes="a\0b")
        path = self.root / "backup.sql"
        path.write_text("previous", encoding="utf-8")
        with self.assertRaises(ValueError):
            save_backup(self.db, path)
        self.assertEqual(path.read_text(encoding="utf-8"), "previous")
        save_backup(self.db, path.with_suffix(".db"))
        self.assertEqual(snapshot(path.with_suffix(".db")), snapshot(self.db.db_path))
