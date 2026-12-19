"""一篇论文的所有 PDF 都能检索，列表只保留一行。"""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.paths import attachment_path
from db.database import Database
from ui.list_filter import ListFilter


class AllPdfSearchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = Database(str(self.root / "library.db"))
        self.pid = self.db.upsert_paper(title="Paper", year=2026)

    def attach(self, path, *, name=None, pid=None):
        fid = self.db.upsert_pdf_file(path, path, 1, 1, filename=name)
        self.db.link_paper_pdf(pid or self.pid, fid)
        return fid

    def test_secondary_name_search_combines_with_year_and_tag_without_rereading(self):
        self.db.set_paper_tags(self.pid, ["重要"])
        (self.root / "main.pdf").touch()
        self.attach("main.pdf")
        other = self.db.upsert_paper(title="Other", year=2025)
        shared = self.attach("hidden/Cafe\u0301 附录.PDF")
        self.db.link_paper_pdf(other, shared)
        self.attach(r"folder\final.pdf")
        index = ListFilter(self.db, 0)
        with patch.object(self.db, "get_connection", side_effect=AssertionError):
            self.assertEqual(len(index.matching("café", "", "")), 2)
            paper, = index.matching("CAFÉ 附录.pdf", "重要", "2026")
            self.assertEqual(index.matching("附录", "重要", "2025"), [])
            self.assertEqual(index.matching("FINAL", "", ""), [paper])
            self.assertEqual(index.matching("hidden", "", ""), [])
            self.assertEqual(index.matching("pdfFinal", "", ""), [])
        self.assertEqual(paper["id"], self.pid)
        self.assertEqual(paper["file_path"], "main.pdf")
        self.assertEqual(paper["file_count"], 3)
        self.assertEqual(paper["file_names"], ("main.pdf", "Cafe\u0301 附录.PDF", "final.pdf"))
        self.assertEqual(self.db.get_papers_by_tag_name("重要"), [paper])

    def test_first_available_path_wins_and_each_candidate_is_checked_at_most_once(self):
        invalid = "x" * 300 + ".pdf"
        self.attach(invalid)
        self.attach("bad\0name.pdf")
        for name in ("first.pdf", "second.pdf", "third.pdf"):
            (self.root / name).touch()
            self.attach(name)
        with patch("db.database.attachment_path", wraps=attachment_path) as resolve:
            paper, = self.db.get_all_papers()
        self.assertEqual([call.args[1] for call in resolve.call_args_list],
                         [invalid, "bad\0name.pdf", "first.pdf"])
        self.assertEqual(paper["file_path"], "first.pdf")
        self.assertEqual(paper["file_name"], "first.pdf")
        self.assertEqual(paper["sha256"], "first.pdf")
        self.assertEqual(paper["file_count"], 5)
        self.assertEqual(paper["file_names"][-1], "third.pdf")

    def test_empty_and_single_attachment_skip_disk_checks_and_share_one_query(self):
        other = self.db.upsert_paper(title="Other")
        self.attach("folder/file.pdf", name="file.pdf", pid=other)
        with patch("db.database.attachment_path", side_effect=AssertionError), \
                patch.object(self.db, "get_connection", wraps=self.db.get_connection) as get:
            records = {p["id"]: p for p in self.db.get_all_papers()}
            get.assert_called_once_with()
        self.assertEqual(records[self.pid]["file_count"], 0)
        self.assertEqual(records[self.pid]["file_names"], ())
        self.assertIsNone(records[self.pid]["file_name"])
        self.assertEqual(records[other]["file_count"], 1)
        self.assertEqual(records[other]["file_names"], ("file.pdf",))

    def test_all_missing_same_basename_still_counts_distinct_links(self):
        self.attach("one/data.pdf")
        self.attach("two/data.pdf")
        paper, = ListFilter(self.db, 0).matching("data.pdf", "", "")
        self.assertEqual(paper["file_names"], ("data.pdf", "data.pdf"))
        self.assertEqual(paper["file_count"], 2)
        self.assertEqual(paper["file_path"], "two/data.pdf")
