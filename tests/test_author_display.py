"""署名显示风格只用于阅读，核对仍需匹配全部作者的姓名和顺序。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.duplicates import pair_for_ids
from core.local_review import suggest_pdf
from core.merge import compare_papers, merged_fields
from core.metadata import prepare_batch
from core.names import author_keys, display_authors, same_authors
from core.scanner import get_file_info
from core.smart_review import SmartOptions, issues, suggest_smart
from db.database import Database

OLD = "Liu, Yang; van der Meer, A.; 张三，李四"
NEW = "Yang Liu; A. van der Meer; 张三; 李四"


class AuthorDisplayTests(unittest.TestCase):
    def test_display_style_explicit_names_and_initials(self):
        text = "Liu，Yang；Anne-Marie O’Neill; H. C. van der Meer; 张三"
        self.assertEqual(display_authors(text, "original"), text)
        self.assertEqual(display_authors(text, "unknown"), text)
        self.assertEqual(display_authors(None, "family"), "")
        family = "Liu, Yang; O’Neill, Anne-Marie; van der Meer, H. C.; 张三"
        given = "Yang Liu; Anne-Marie O’Neill; H. C. van der Meer; 张三"
        self.assertEqual(display_authors(text, "family"), family)
        self.assertEqual(display_authors(text, "given"), given)
        self.assertEqual(display_authors(family, "given"), given)
        self.assertEqual(display_authors(given, "family"), family)
        self.assertTrue(same_authors(family, given))

    def test_leave_ambiguous_names_and_institutions_alone(self):
        for value in ("刘洋，王明", "{A and {B}; C}", "University of California, Berkeley",
                      "Yang Liu, Ming Fan", "Doe, Jr., Bob", "Yang Liu et al.", "Li Wei*",
                      "LIU Yang", "World Health Organization", "Anonymous"):
            with self.subTest(value=value):
                self.assertEqual(display_authors(value, "family"), value)
                self.assertEqual(display_authors(value, "given"), value)

    def test_standard_comparison_preserves_position_and_multiplicity(self):
        for left, right in ((OLD, NEW), ("刘 洋，王 明", "刘洋; 王明"),
                            ("Y. Liu & John Doe", "Liu，Y.; Doe, John"),
                            ("LIU, YANG；李四、王五", "Yang Liu; 李四; 王五"),
                            ("A. B. Chen", "Chen, A.B.")):
            with self.subTest(left=left):
                self.assertTrue(same_authors(left, right))
                self.assertTrue(same_authors(right, left))
        for left, right in (("Liu Yang", "Yang Liu"), ("Liu, Y.", "Yang Liu"),
                            ("刘洋", "Yang Liu"), ("Liu, Yang; 王明", "王明; Yang Liu"),
                            ("Yang Liu; Yang Liu", "Liu, Yang"), (NEW, NEW + "; 王明"),
                            ("Yang Liu, Ming Fan", "Ming Fan Yang Liu"),
                            ("unknown", "anonymous"), ("Liu, Yang; ?", "Yang Liu; unknown"),
                            (None, "Liu, Yang")):
            with self.subTest(left=left):
                self.assertFalse(same_authors(left, right))
        self.assertEqual(author_keys("张三, 李四"), ("张三", "李四"))
        self.assertNotIn("authors", issues({"authors": "张三，李四"}))
        self.assertIn("authors", issues({"authors": "Liu, Yang"}))


class AuthorComparisonTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(folder / "sample.db"))
        self.title = "Daily rainfall predictions"
        self.pid = self.db.upsert_paper(title=self.title, authors=OLD)
        path = folder / "sample.pdf"
        path.write_bytes(b"%PDF-1.7\nsynthetic fixture")
        self.db.link_paper_pdf(self.pid, self.db.upsert_pdf_file(**dict(get_file_info(path), path=path.name)))
        self.batch = prepare_batch(self.db, [self.pid], pdf_rows=self.db.get_all_papers())
        self.paper = self.batch.papers[0]
        self.extract = self.enterContext(patch("core.extractor.extract_metadata_from_pdf", return_value={
            "title": self.title, "authors": NEW, "text": "synthetic", "year": 2023,
        }))

    def test_pdf_model_and_smart_ignore_format_changes_without_losing_year(self):
        with patch("core.model_review.model_fields", return_value={"authors": OLD, "year": 2023}):
            model = suggest_pdf(self.db, self.batch, self.paper, model_settings={})
        self.assertIn("与本地一致", model.note)
        self.assertNotIn("与本地不同", model.note)
        for result in (model, suggest_pdf(self.db, self.batch, self.paper),
                       suggest_smart(self.db, self.batch, self.paper, SmartOptions())):
            self.assertEqual(result.values, {"year": 2023})
        self.assertEqual(self.db.get_paper_by_id(self.pid)["authors"], OLD)
        self.extract.return_value["authors"] = "Yang Liu; 李四; 张三"
        self.assertIn("authors", suggest_pdf(self.db, self.batch, self.paper).values)

    def test_merge_keeps_primary_spelling_without_a_conflict(self):
        other = self.db.upsert_paper(title=self.title, authors=NEW)
        with self.db.connection() as conn:
            pair = pair_for_ids(conn, self.pid, other)
        comparison = compare_papers(self.db, pair)
        self.assertNotIn("authors", comparison.conflicts)
        self.assertEqual(merged_fields(comparison, self.pid, {})["authors"], OLD)
        self.assertEqual(merged_fields(comparison, other, {})["authors"], NEW)
