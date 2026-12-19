"""用合成题头测试 OCR 到题录字段的边界，测试不调用在线服务。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fitz

from core.extractor import (
    extract_authors_from_ocr,
    extract_metadata_from_pdf,
    extract_title_from_ocr,
)
from core.publisher_front import extract_publisher_front


class HeaderTests(unittest.TestCase):
    def test_title_continuation_is_not_a_name(self):
        for label in ("", "Authors: "):
            with self.subTest(label=label):
                text = ("Daily rainfall predictions\nHidden in Concurrent Forecasts\n" + label
                        + "Alice North; Bob West; Carmen Blue\nAbstract")
                self.assertEqual(extract_title_from_ocr(text), "Daily rainfall predictions Hidden in Concurrent Forecasts")
                self.assertEqual(extract_authors_from_ocr(text), "Alice North; Bob West; Carmen Blue")

    def test_multiline_byline(self):
        text = ("Weather Studies\njournal homepage: https://example.invalid\nCheck for\n"
                "Seasonal rainfall forecasts and\nocean circulation\n"
                "Alex North a,∗, Claire Stone a\n, Robin West b\n, Rae Lee a\nb School of Meteorology\nAbstract")
        self.assertEqual(extract_title_from_ocr(text), "Seasonal rainfall forecasts and ocean circulation")
        self.assertEqual(extract_authors_from_ocr(text), "Alex North; Claire Stone; Robin West; Rae Lee")

    def test_markdown_html_math_and_superscripts(self):
        text = ("![](https://example.invalid/banner.jpg)\n# **Seasonal rainfall forecasts**\n"
                "<p>Alex North<sup>a,b,*</sup>, Claire Stone$^{c}$,<br/>"
                "Robin West¹,* and Rae Leeᵇ</p>\nAbstract")
        self.assertEqual(extract_title_from_ocr(text), "Seasonal rainfall forecasts")
        self.assertEqual(extract_authors_from_ocr(text), "Alex North; Claire Stone; Robin West; Rae Lee")

    def test_chinese_broken_between_names_and_inside_name(self):
        text = "城市园林灌溉模型\n作者：\n郭甲\n，孙乙，沈\n丙，周丁\n收稿日期"
        self.assertEqual(extract_authors_from_ocr(text), "郭甲; 孙乙; 沈丙; 周丁")
        text = "城市园林灌溉模型\n郭甲1 孙乙2 沈丙3 周丁1\n摘要"
        self.assertEqual(extract_authors_from_ocr(text), "郭甲; 孙乙; 沈丙; 周丁")

    def test_author_only_selection_and_short_title(self):
        raw = "Alex North^1, Claire Stone^2, Robin West^3"
        self.assertIsNone(extract_title_from_ocr(raw))
        self.assertEqual(extract_authors_from_ocr(raw), "Alex North; Claire Stone; Robin West")
        text = "Rainfall\nAlex North,\nClaire Stone, and\nRobin West\nAbstract"
        self.assertEqual(extract_title_from_ocr(text), "Rainfall")
        self.assertEqual(extract_authors_from_ocr(text), "Alex North; Claire Stone; Robin West")

    def test_preserve_name_order_and_spelling(self):
        for names in ("North, Alex; West, Robin", "Jorge García; Ana María Silva; J. M. van der Meer; P. O’Neil"):
            with self.subTest(names=names):
                self.assertEqual(extract_authors_from_ocr("Seasonal rainfall forecasts\nAuthors: " + names), names)

    def test_discard_grades_not_other_authors(self):
        text = ("Seasonal rainfall forecasts\nAlex North, Member, IEEE,\nClaire Stone, Senior Member, IEEE,"
                " and Robin West (Fellow, IEEE)\nAbstract")
        self.assertEqual(extract_authors_from_ocr(text), "Alex North; Claire Stone; Robin West")

    def test_conference_columns(self):
        text = ("Seasonal rainfall forecasts\nAlex North*\nPublic University\nCity, Country\n"
                "alex@example.invalid\nLee West†\nPublic University\nwest@example.invalid\nAbstract")
        self.assertEqual(extract_authors_from_ocr(text), "Alex North; Lee West")

    def test_never_pick_an_affiliation_or_a_reference(self):
        text = ("Seasonal rainfall forecasts\nHidden in Concurrent Forecasts\nPublic University\n"
                "Abstract\nAuthors: Alex North and Claire Stone\nReferences\nBob West")
        self.assertIsNone(extract_authors_from_ocr(text))

    def test_publisher_with_affiliation_letters_on_the_baseline(self):
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((40, 40), "Journal of Seasons 6 (2023) 22-23", fontsize=8)
            page.insert_text((40, 80), "journal homepage: www.elsevier.com/locate/example", fontsize=8)
            page.insert_text((40, 115), "Seasonal rainfall forecasts", fontsize=15)
            page.insert_text((40, 144), "Alex North a,b,*, Claire Stone a, Robin West b", fontsize=11)
            self.assertEqual(extract_publisher_front(doc)["authors"], "Alex North; Claire Stone; Robin West")

    def test_pdf_author_can_be_extended_only_when_first_name_matches(self):
        title = "Seasonal rainfall forecasts"
        with TemporaryDirectory() as directory, patch("core.local_ocr.scan_text", return_value=""):
            for metadata_author, expected in (
                    ("North, Alex", "Alex North; Claire Stone; Robin West"),
                    ("Mary South", "Mary South"),
                    ("Alex North; Sam Hill", "Alex North; Sam Hill")):
                with self.subTest(metadata_author=metadata_author):
                    path = Path(directory) / "test.pdf"
                    with fitz.open() as doc:
                        page = doc.new_page()
                        page.insert_text((20, 40), title + "\nAlex North, Claire Stone, Robin West\nAbstract")
                        doc.set_metadata({"title": title, "author": metadata_author})
                        doc.save(path)
                    self.assertEqual(extract_metadata_from_pdf(str(path))["authors"], expected)
