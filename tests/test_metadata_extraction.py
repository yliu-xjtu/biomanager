"""生成临时 PDF，离线验证题录提取和存库时的自动关联边界。"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fitz

from core.extractor import (
    correct_ocr_text,
    extract_authors_from_ocr,
    extract_doi_from_text,
    extract_metadata_from_pdf,
    extract_title_from_ocr,
    extract_venue_from_text,
    extract_year_from_text,
)
from core.resolver import detect_publication_type
from core.scanner import import_paper
from db.database import Database

TITLE = "Robust Inference for Power Distribution Networks"
UNRELATED = "Long Distance Migration of Antarctic Seabirds"
DOI = "10.1234/abc"
BODY = "Abstract: " + "This study addresses the condition of power networks. " * 6


class TextExtractionTests(unittest.TestCase):
    def test_fgcs_header_supplies_journal_and_year_without_becoming_the_title(self):
        venue = "Future Generation Computer Systems"
        text = f"{venue} 49 (2015) 94–103\n{TITLE}\nMing Li, Yang Liu\nAbstract"
        self.assertEqual(extract_title_from_ocr(text), TITLE)
        self.assertEqual(extract_venue_from_text(text), venue)
        self.assertEqual(extract_year_from_text(text), 2015)
        for name in (venue, "FGCS", "Future Gener. Comput. Syst."):
            self.assertEqual(detect_publication_type(name), "journal")
        self.assertEqual(detect_publication_type("2026 FGCS Workshop"), "conference")

    def test_compound_doi_suffix_and_outer_punctuation(self):
        suffix = "(SICI)1099-0844(199912)17:4<290::AID-CBF849>3.0.CO;2-P"
        for line, doi in [
            (f"DOI: 10.1002/{suffix}.", "10.1002/" + suffix.lower()),
            ("(https://doi.org/10.1200/abc(def)).", "10.1200/abc(def)"),
            ("Digital Object Identifier 10.1007/978-3-4_7/v2", "10.1007/978-3-4_7/v2"),
            ("**DOI：** [10.1234/ABC](https://doi.org/10.1234/abc)", DOI),
            ("10.1234/ABC\nDOI: 10.1234/abc\nReferences\n10.1000/cited", DOI),
        ]:
            with self.subTest(line=line):
                self.assertEqual(extract_doi_from_text(line), doi)

    def test_references_and_multiple_dois_are_not_identifiers(self):
        for line in (
            "VI. REFERENCES\nDOI: 10.1000/other", "## 参考文献\n10.1000/other",
            "[1] A paper in a journal\nhttps://doi.org/10.1000/other",
            "We use a dataset (DOI: 10.1000/dataset).", "Introduction\n10.1000/other",
            "10.1000/one 10.1000/two", "DOI: 10.1000/one\nDOI: 10.1000/two",
            "DOI:10.1000/one;10.1000/two", "DOI:10.123/bad",
            "DOI:10.1000/one\nPrevious version: 10.1000/two",
            "DOI: 10.1234/broken-\nsuffix", "10.1234/missing(close",
        ):
            with self.subTest(line=line):
                self.assertIsNone(extract_doi_from_text(line))

    def test_publication_year_beats_citations_dates_and_doi(self):
        text = ("Received 2023; accepted 2024; Published online: 5 May 2026\n"
                "Copyright 2025\nDOI: 10.2022/journal.2022.10\n"
                "References\n[1] 2019\n[2] 2019\n[3] 2019")
        self.assertEqual(extract_year_from_text(text), 2026)
        self.assertEqual(extract_year_from_text("© 2025 IEEE\nPublished online 2024"), 2024)
        self.assertEqual(extract_year_from_text("电力系统学报，第10卷，2025年"), 2025)
        self.assertIsNone(extract_year_from_text("DOI: 10.2021/example.2019\nReferences\n2018"))
        self.assertIsNone(extract_year_from_text("Abstract: We analyze the 2018 and 2019 data."))

    def test_ocr_does_not_invent_names_or_return_running_header(self):
        text = ("IEEE Transactions on Power Systems, Vol. 15\n"
                "## Energy Systems in China\nTing Wang and Yang Liu\n"
                "Department of Engineering\nAbstract: New results")
        self.assertEqual(correct_ocr_text(text), text)
        self.assertEqual(extract_title_from_ocr(text), "Energy Systems in China")
        self.assertEqual(extract_authors_from_ocr(text), "Ting Wang and Yang Liu")
        self.assertIsNone(extract_authors_from_ocr(TITLE + "\nAbstract: New results"))
        self.assertIsNone(extract_title_from_ocr("DOI: 10.1000/example\nAbstract: " + TITLE))
        chinese = "电力系统学报\n配电网状态估计方法\n张三、李四\n摘要：一种方法"
        self.assertEqual(extract_title_from_ocr(chinese), "配电网状态估计方法")
        self.assertEqual(extract_authors_from_ocr(chinese), "张三、李四")

    def test_wrapped_title_is_not_an_author(self):
        text = "Robust Inference for\nPower Distribution Networks\nYang Liu\nAbstract"
        self.assertEqual(extract_title_from_ocr(text), TITLE)
        self.assertEqual(extract_authors_from_ocr(text), "Yang Liu")


class PDFImportTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = Database(str(self.root / "library.db"))
        mock = patch("core.resolver.resolve_doi", return_value=(None, 0, "none", {}))
        self.addCleanup(mock.stop)
        self.resolve = mock.start()

    def pdf(self, first_page, *more, title=TITLE, author="Yang Liu"):
        path = self.root / "paper.pdf"
        with fitz.open() as doc:
            for text in (first_page, *more):
                page = doc.new_page()
                self.assertGreaterEqual(page.insert_textbox(page.rect, text), 0)
            doc.set_metadata({"title": title, "author": author, "subject": "Not the title"})
            path.write_bytes(doc.tobytes())
        return path

    def add(self, path):
        paper_id = import_paper(self.db, str(path), path.name)
        paper = self.db.get_paper_by_pdf_path(path.name)
        self.assertEqual(paper["id"], paper_id)
        return paper

    def test_blank_first_page_cannot_take_metadata_from_later_references(self):
        path = self.pdf("", f"DOI: {DOI}\nPublished 2025\n{BODY}", title="Untitled", author="")
        meta = extract_metadata_from_pdf(str(path))
        self.assertEqual(meta["page_count"], 2)
        self.assertIsNone(meta["title"])
        paper = self.add(path)
        self.assertEqual((paper["title"], paper["doi"], paper["year"], paper["parse_status"]),
                         (path.name, None, None, "needs_ocr"))
        self.resolve.assert_not_called()

    def test_placeholder_metadata_replaced_from_article_header(self):
        path = self.pdf("IEEE Trans. Power Syst.\n" + TITLE + "\nLi Wei and Yang Liu\n" + BODY,
                        title="Microsoft Word - draft.docx", author="")
        paper = self.add(path)
        self.assertEqual((paper["title"], paper["authors"], paper["venue"]),
                         (TITLE, "Li Wei; Yang Liu", "IEEE Transactions on Power Systems"))

    def test_ambiguous_or_reference_only_doi_cannot_attach_to_existing_paper(self):
        old = self.db.upsert_paper(title=TITLE, doi=DOI)
        for i, text in enumerate((f"DOI: {DOI}\nDOI: 10.1234/another\n{BODY}",
                                  f"{BODY}\nReferences\nDOI: {DOI}")):
            with self.subTest(text=text[:35]):
                path = self.pdf(text).rename(self.root / f"item{i}.pdf")
                paper = self.add(path)
                self.assertNotEqual(paper["id"], old)
                self.assertEqual((paper["doi"], paper["parse_status"]), (None, "needs_review"))
        self.resolve.assert_not_called()

    def test_matching_doi_does_not_override_conflicting_existing_title(self):
        old = self.db.upsert_paper(title=UNRELATED, doi=DOI)
        before = self.db.get_paper_by_id(old)
        paper = self.add(self.pdf(f"DOI: {DOI}\n{BODY}"))
        self.assertNotEqual(paper["id"], old)
        self.assertEqual((paper["title"], paper["doi"], paper["parse_status"]),
                         (TITLE, None, "needs_review"))
        self.assertEqual(self.db.get_paper_by_id(old), before)
        self.resolve.assert_not_called()

    def test_confirmed_local_doi_links_without_overwriting_metadata(self):
        old = self.db.upsert_paper(title=TITLE, doi=DOI, authors="Manually edited")
        paper = self.add(self.pdf(f"DOI: {DOI}\n{BODY}\nReferences\n10.1234/other"))
        self.assertEqual((paper["id"], paper["authors"], paper["parse_status"]),
                         (old, "Manually edited", "success"))
        self.resolve.assert_not_called()

    def test_auto_lookup_cannot_attach_to_an_unrelated_local_record(self):
        old = self.db.upsert_paper(title=UNRELATED, doi=DOI)
        self.resolve.return_value = (DOI, 99, "auto", {"title": TITLE, "authors": "Someone Else"})
        paper = self.add(self.pdf(BODY))
        self.assertNotEqual(paper["id"], old)
        self.assertEqual((paper["authors"], paper["doi"], paper["parse_status"]),
                         ("Yang Liu", None, "needs_review"))

    def test_reviewed_or_inconsistent_response_cannot_overwrite_local_metadata(self):
        for i, response in enumerate((
            (None, 50, "review", {"title": UNRELATED, "year": 2012}),
            (DOI, 100, "doi_lookup", {"title": UNRELATED, "year": 2012}),
            (DOI, 100, "doi_lookup", {"title": TITLE, "year": 2012, "doi": "10.1000/other"}),
            ("10.1000/other", 100, "doi_lookup", {"title": TITLE, "year": 2012}),
        )):
            with self.subTest(response=response):
                self.resolve.return_value = response
                path = self.pdf(f"DOI: {DOI}\nPublished 2025\n{BODY}\n{i}").rename(self.root / f"p{i}.pdf")
                paper = self.add(path)
                self.assertEqual((paper["doi"], paper["title"], paper["year"], paper["parse_status"]),
                                 (None, TITLE, 2025, "needs_review"))

    def test_resolved_author_and_venue_are_normalized_without_mistaking_journal_for_conference(self):
        self.resolve.return_value = (DOI, 100, "doi_lookup", {
            "title": TITLE, "authors": "Li Wei and Yang Liu", "venue": "Proceedings of the IEEE",
        })
        paper = self.add(self.pdf(f"DOI: {DOI}\n{BODY}"))
        self.assertEqual((paper["authors"], paper["doi"], paper["entry_type"], paper["publication_type"]),
                         ("Li Wei; Yang Liu", DOI, "article", "journal"))
        self.assertEqual(paper["parse_status"], "success")
