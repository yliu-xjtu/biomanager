import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from db.database import Database


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = Database(str(self.root / "library.db"))

    def test_no_doi_is_not_an_identity(self):
        ids = [self.db.upsert_paper(title=str(i), doi=doi)
               for i, doi in enumerate((None, "", "  ", "doi: "))]
        self.assertEqual(len(set(ids)), 4)
        for pid in ids:
            self.db.update_paper(pid, doi=" ")
            row = self.db.get_paper_by_id(pid)
            self.assertIsNone(row["doi"])
            self.assertIsInstance(row["updated_at"], (int, float))

    def test_doi_case_and_url_variants_preserve_existing_id(self):
        pid = self.db.upsert_paper(title="Original", doi="10.1234/abc")
        with self.db.connection() as conn:
            conn.execute("UPDATE papers SET doi='https://doi.org/10.1234/ABC' WHERE id=?", (pid,))
        self.assertEqual(self.db.upsert_paper(doi="doi: 10.1234/abc", title="New"), pid)
        self.assertEqual(self.db.upsert_paper(doi="10.1234/ABC", title="Wrong", preserve_existing=True), pid)
        self.assertEqual(self.db.get_paper_by_doi("10.1234/abc")["title"], "New")
        other = self.db.upsert_paper(title="Other")
        with self.assertRaises(ValueError):
            self.db.update_paper(other, doi="10.1234/abc", title="Wrong")
        self.assertEqual(self.db.get_paper_by_id(other)["title"], "Other")

    def test_concurrent_no_doi_import_rechecks_hash_under_write_lock(self):
        from concurrent.futures import ThreadPoolExecutor

        def save(name):
            pdf = dict(path=name, sha256="same", size=1, mtime=1, parse_status="needs_ocr")
            return self.db.save_import(pdf, fields={"title": name})

        with ThreadPoolExecutor(max_workers=2) as workers:
            ids = list(workers.map(save, ["one.pdf", "two.pdf"]))
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(len(self.db.get_all_papers()), 1)
        self.assertEqual(set(self.db.get_all_for_export()[0]["file_paths"].split("; ")), {"one.pdf", "two.pdf"})

    def test_link_failure_rolls_back_all_steps(self):
        pdf = dict(path="a.pdf", sha256="abc", size=9, mtime=1)
        with patch.object(self.db, "link_paper_pdf", side_effect=sqlite3.IntegrityError):
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.save_import(pdf, fields={"title": "new"})
        self.assertEqual(self.db.get_all_papers(), [])
        self.assertIsNone(self.db.get_pdf_by_path("a.pdf"))
        pid = self.db.save_import(pdf, fields={"title": "original"})
        with patch.object(self.db, "link_paper_pdf", side_effect=sqlite3.IntegrityError):
            with self.assertRaises(sqlite3.IntegrityError):
                self.db.save_import(dict(pdf, path="b.pdf"), paper_id=pid, replace_path="a.pdf")
        self.assertEqual(self.db.get_paper_by_pdf_path("a.pdf")["id"], pid)
        self.assertIsNone(self.db.get_pdf_by_path("b.pdf"))

    def test_multifile_listing_preserves_all_links_and_replaces_only_one(self):
        pid = self.db.upsert_paper(title="One")
        self.db.set_paper_tags(pid, ["tag"])
        for path in ["first", "second"]:
            pdf_id = self.db.upsert_pdf_file(path, path, 1, 1)
            self.db.link_paper_pdf(pid, pdf_id)
        self.assertEqual(len(self.db.get_all_papers()), 1)
        self.assertEqual(len(self.db.get_papers_by_tag_name("tag")), 1)
        self.db.save_import(dict(path="third", sha256="third", size=1, mtime=1),
                            paper_id=pid, replace_path="first")
        self.assertEqual(set(self.db.get_all_for_export()[0]["file_paths"].split("; ")), {"second", "third"})

    def test_changed_hash_invalidates_only_its_fulltext_and_deletion_cascades(self):
        pid = self.db.upsert_paper(title="New")
        self.db.set_paper_tags(pid, ["paper"])
        fid = self.db.upsert_pdf_file("a", "sha", 1, 1, "success")
        self.db.link_paper_pdf(pid, fid)
        self.db.save_fulltext(fid, "original")
        self.assertEqual(self.db.upsert_pdf_file("a", "sha", 1, 2, "success"), fid)
        self.assertEqual(self.db.get_fulltext(fid), "original")
        self.assertEqual(self.db.upsert_pdf_file("a", "changed", 2, 2, "success"), fid)
        self.assertIsNone(self.db.get_fulltext(fid))
        self.db.save_fulltext(fid, "replacement")
        self.db.delete_paper(pid)
        self.assertIsNone(self.db.get_fulltext(fid))
        with self.db.connection() as conn:
            self.assertFalse(list(conn.execute("PRAGMA foreign_key_check")))
            self.assertEqual(conn.execute("SELECT count(*) FROM paper_tags").fetchone()[0], 0)

    def test_migration_precedes_indexes_and_rolls_back_on_error(self):
        with self.db.connection() as conn:
            schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='papers'").fetchone()[0]
            conn.execute("DROP TABLE papers")
            conn.execute(schema.replace("publication_type TEXT DEFAULT 'journal',", ""))
            conn.execute("INSERT INTO papers(title) VALUES ('old')")
        db = Database(self.db.db_path)
        self.assertEqual(db.get_all_papers()[0]["publication_type"], "journal")
        with db.connection() as conn:
            conn.execute("DROP TABLE papers")
            conn.execute("CREATE TABLE papers(id INTEGER PRIMARY KEY, doi TEXT, title TEXT)")
        with self.assertRaises(ValueError):
            Database(db.db_path)
        with db.connection() as conn:
            self.assertEqual([r[1] for r in conn.execute("PRAGMA table_info(papers)")], ["id", "doi", "title"])
