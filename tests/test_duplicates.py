"""历史库重复候选。直接写旧式 DOI，以绕过新版本的入库去重。"""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.duplicates import find_duplicates, pair_for_ids
from db.database import Database


def ids(pair):
    return pair.left["id"], pair.right["id"]


class DuplicateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Database(str(Path(temp.name) / "文献库 #1.db"))

    def paper(self, title=None, year=None, authors=None, doi=None):
        with self.db.connection() as conn:
            return conn.execute("""
                INSERT INTO papers(title, year, authors, doi, notes)
                VALUES (?, ?, ?, ?, '人工笔记')
            """, (title, year, authors, doi)).lastrowid

    def attach(self, paper_id, path, digest, status="success"):
        file_id = self.db.upsert_pdf_file(path, digest, 100, 1.0, parse_status=status)
        self.db.link_paper_pdf(paper_id, file_id)
        return file_id

    def traced_scan(self):
        connect = sqlite3.connect
        statements = []

        def traced(path, **kwargs):
            conn = connect(path, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        with patch("core.duplicates.sqlite3.connect", side_effect=traced):
            return find_duplicates(self.db), statements

    def test_legacy_doi_and_all_metadata_returned_without_writes(self):
        a = self.paper(doi=" DOI: 10.1234/Paper.A ")
        b = self.paper(doi="https://dx.doi.org/10.1234/paper.a")
        c = self.paper(doi="10.1234/PAPER.A")
        expected = self.db.get_paper_by_id(a)
        pairs, statements = self.traced_scan()
        self.assertEqual([ids(p) for p in pairs], [(a, b), (a, c), (b, c)])
        self.assertEqual(pairs[0].left, expected)
        self.assertEqual(pairs[0].right["notes"], "人工笔记")
        self.assertTrue(all(p.reasons == ("DOI 相同",) and not p.doi_conflict for p in pairs))
        self.assertFalse(any("pdf_fulltext" in sql.lower() for sql in statements))
        self.assertEqual(self.db.get_paper_by_id(a), expected)

    def test_read_only_scan_cannot_recreate_a_missing_library(self):
        path = Path(self.db.db_path)
        path.unlink()
        with self.assertRaises(sqlite3.OperationalError):
            find_duplicates(self.db)
        self.assertFalse(path.exists())

    def test_title_normalization_must_not_fold_distinct_dois(self):
        for left, right in (("Straße", "STRASSE"), ("ABCD", "ＡＢＣＤ")):
            self.paper("Records for " + left, 2025, doi="10.1234/" + left)
            self.paper("Records for " + right, 2025, doi="10.1234/" + right)
        pairs = find_duplicates(self.db)
        self.assertEqual(len(pairs), 2)
        self.assertTrue(all(p.doi_conflict and p.reasons == ("标题和年份相同",) for p in pairs))

    def test_unicode_title_and_first_author(self):
        a = self.paper("Ｒｅｌｉａｂｌｅ：Data‐Driven Systems", 2024, "Li, Ming; Wang, Yi")
        b = self.paper("reliable  data driven systems.", 2024, "Ming Li and A Smith")
        c = self.paper("配 电 网 安全分析", authors="刘 洋；其他")
        d = self.paper("配电网安全分析", authors="刘洋")
        e = self.paper("配电网安全分析", authors="刘明")
        pairs = find_duplicates(self.db)
        self.assertEqual([ids(p) for p in pairs], [(a, b), (c, d)])
        self.assertEqual(pairs[0].reasons, ("标题和年份相同", "标题和第一作者相同"))
        self.assertEqual(pairs[1].reasons, ("标题和第一作者相同",))
        with self.db.connection() as conn:
            self.assertIsNone(pair_for_ids(conn, c, e))

    def test_no_transitive_match_and_conflicting_dois_are_visible(self):
        a = self.paper(doi="10.1234/alpha")
        b = self.paper(doi="https://doi.org/10.1234/ALPHA")
        c = self.paper(doi="10.1234/beta")
        self.attach(b, "one.pdf", "ab" * 32)
        self.attach(c, "two.pdf", "AB" * 32, "needs_review")
        pairs = find_duplicates(self.db)
        self.assertEqual([ids(p) for p in pairs], [(a, b), (b, c)])
        self.assertEqual(pairs[1].reasons, ("PDF 指纹相同",))
        self.assertTrue(pairs[1].doi_conflict)
        with self.db.connection() as conn:
            self.assertIsNone(pair_for_ids(conn, a, c))
            self.assertEqual(pair_for_ids(conn, c, b), pairs[1])

    def test_multiple_attachments_cannot_duplicate_pairs_or_match_themselves(self):
        a = self.paper()
        b = self.paper()
        self.attach(a, "one.pdf", "a" * 64)
        self.attach(a, "copy.pdf", "a" * 64)
        self.attach(a, "two.pdf", "b" * 64)
        self.attach(b, "three.pdf", "a" * 64)
        self.attach(b, "four.pdf", "b" * 64)
        pair, = find_duplicates(self.db)
        self.assertEqual(ids(pair), (a, b))
        self.assertEqual(pair.reasons, ("PDF 指纹相同",))

    def test_shared_valid_attachment_even_if_no_hash_was_saved(self):
        a = self.paper()
        b = self.paper()
        f = self.attach(a, "shared.pdf", "", "needs_ocr")
        self.db.link_paper_pdf(b, f)
        pair, = find_duplicates(self.db)
        self.assertEqual(ids(pair), (a, b))
        self.assertEqual(pair.reasons, ("关联同一 PDF",))

    def test_invalid_or_dangling_evidence_is_ignored(self):
        a = self.paper(doi="doi: 10.123/short")
        b = self.paper(doi="10.123/SHORT")
        self.paper(doi="10.1234/")
        self.paper(doi="doi:10.1234/")
        self.paper(doi="10.1234/...")
        self.paper(doi="doi:10.1234/...")
        self.paper(doi="10.1234/bad doi")
        self.paper(doi="https://doi.org/10.1234/bad doi")
        for i, digest in enumerate(("", "z" * 64, "abcdef")):
            self.attach(a, f"a{i}.pdf", digest)
            self.attach(b, f"b{i}.pdf", digest)
        for status in ("failed", "pending"):
            f = self.attach(a, f"{status}.pdf", "1" * 64, status)
            self.db.link_paper_pdf(b, f)
        with self.db.connection() as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.executemany("INSERT INTO paper_files VALUES (?, 999)", [(a,), (b,)])
        self.assertEqual(find_duplicates(self.db), [])

    def test_weak_titles_and_uncorroborated_metadata_are_ignored(self):
        for _ in range(2):
            for title in (None, "A", "Introduction", "some filename.pdf", "2025 0000"):
                self.paper(title, 2025, "A. Smith")
            self.paper("Similar Titles Alone", authors="Unknown")
            self.paper("No usable year", year=0)
        self.paper("Analysis of C++ systems", 2025)
        self.paper("Analysis of C systems", 2025)
        self.paper("Model version 1.2", 2025)
        self.paper("Model version 12", 2025)
        self.assertEqual(find_duplicates(self.db), [])

    def test_pair_for_ids_uses_live_transaction_without_committing(self):
        a = self.paper("Sensor Measurements", 2023)
        b = self.paper("Sensor Measurements", 2023)
        original, = find_duplicates(self.db)
        with self.db.connection() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE papers SET year=2024 WHERE id=?", (b,))
            self.assertIsNone(pair_for_ids(conn, a, b))
            self.assertIsNone(pair_for_ids(conn, a, a))
            self.assertIsNone(pair_for_ids(conn, a, 9999))
            self.assertIs(conn.row_factory, sqlite3.Row)
            self.assertTrue(conn.in_transaction)
            conn.rollback()
            self.assertEqual(pair_for_ids(conn, b, a), original)

    def test_large_group_is_bounded_and_other_direct_matches_are_retained(self):
        with self.db.connection() as conn:
            conn.executemany("INSERT INTO papers(title, year) VALUES (?, 2024)",
                             [("Recurring Notes",)] * 1200)
            conn.execute("UPDATE papers SET authors='B. Smith' WHERE id IN (5, 6)")
        pairs, statements = self.traced_scan()
        self.assertEqual(len(pairs), 1200)
        self.assertEqual(ids(pairs[0]), (5, 6))
        self.assertEqual([ids(p) for p in pairs[1:]], [(1, i) for i in range(2, 1201)])
        self.assertLessEqual(sum(s.lstrip().upper().startswith("SELECT") for s in statements), 5)
        with self.db.connection() as conn:
            other = pair_for_ids(conn, 3, 2)
            self.assertEqual(ids(other), (2, 3))
            self.assertEqual(other.reasons, ("标题和年份相同",))
