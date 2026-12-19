"""仅使用虚构的本地 PDF，涵盖从首页识别到入库前的保护。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import fitz

from core.extractor import (
    _author_value, _filename_hints, extract_metadata_from_pdf, extract_title_from_ocr,
    extract_authors_from_ocr,
)
from core.local_ocr import find_tessdata, local_ocr_page, scan_text, volume_from_header
from core.scanner import _paper_metadata


class OfflineFieldsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "sample.pdf"

    def make_pdf(self, text, *, image=False):
        with fitz.open() as original:
            page = original.new_page(width=440, height=360)
            page.insert_text((25, 48), text, fontsize=21)
            if not image:
                original.save(str(self.path))
                return
            with fitz.open() as copy:
                flat = copy.new_page(width=440, height=360)
                flat.insert_image(flat.rect, pixmap=page.get_pixmap(dpi=165))
                copy.save(str(self.path))

    def test_filename_must_agree_with_actual_title_and_imprint(self):
        name = "2023-示例评论-城市绿地分布的长期调查_张某.pdf"
        title = "城市绿地分布的长期调查"
        self.assertFalse(_filename_hints(dict(title="海上运输航线的变化规律", year=2023), name, {}))
        self.assertFalse(_filename_hints(dict(title=title, year=2021), name, {}))
        item = dict(title=title, year=2023)
        self.assertEqual(_filename_hints(item, name, {}), ("venue",))
        self.assertEqual(item["venue"], "示例评论")
        item.pop("year")
        self.assertFalse(_filename_hints(item, name, {"creationDate": "D:20241201"}))
        self.assertEqual(_filename_hints(item, name, {"creationDate": "D:20231201"}), ("year",))
        self.assertEqual(item["year"], 2023)
        self.assertEqual(_author_value("J.Smith", title), "J.Smith")
        self.assertFalse(_author_value("www.example.com", title))

    def test_conflicting_dois_leave_no_merge_key(self):
        self.make_pdf("River Study Methods\nDOI: 10.1234/one")
        with patch("core.extractor._page_fields", return_value=({"doi": "10.1234/two"}, "ieee")):
            result = extract_metadata_from_pdf(str(self.path))
        self.assertTrue(result["doi_uncertain"])
        self.assertIsNone(result["doi"])

    def test_complete_layout_keeps_imprint_without_online_lookup(self):
        meta = dict(layout="zh", title="城市绿地分布的长期调查", authors="张某", venue="示例评论",
                    year=2023, text="示例评论·园林专刊", pages="1-5", filename_hints=("year",))
        with patch("core.resolver.resolve_doi") as online:
            fields, status = _paper_metadata(meta, self.path.name)
            self.assertEqual((fields["publication_type"], fields["pages"], status),
                             ("journal", "1-5", "needs_review"))
            meta.update(filename_hints=(), volume="3", issue="2", doi="10.1234/test")
            fields, status = _paper_metadata(meta, self.path.name)
            self.assertEqual((fields["volume"], fields["issue"], status), ("3", "2", "success"))
            online.assert_not_called()

    def test_volume_needs_both_scripts_and_matching_year(self):
        self.make_pdf("Sample", image=True)
        with fitz.open(str(self.path)) as doc, patch("core.local_ocr.find_tessdata", return_value="models"), \
                patch("core.local_ocr.read_page") as reader:
            page = doc[0]
            with patch.object(page, "get_image_info", return_value=[{"bbox": (0, 0, 440, 32)}]):
                for value in ("第12卷 Vol. 13 2023", "第12卷 Vol. 12 2024", "第12卷 2023"):
                    reader.return_value = value
                    self.assertIsNone(volume_from_header(page, 2023))
                reader.return_value = "第１２卷 Vol. 12 2023"
                self.assertEqual(volume_from_header(page, 2023), "12")

    def test_digital_page_and_missing_models_never_start_recognition(self):
        self.make_pdf("Sample", image=True)
        with fitz.open(str(self.path)) as doc, patch("core.local_ocr.find_tessdata", return_value=None), \
                patch("core.local_ocr.read_page") as reader, patch("requests.post") as post:
            self.assertFalse(scan_text(doc[0], ""))
            self.assertIn("[OCR Error]", local_ocr_page(str(self.path)))
            with patch("core.local_ocr.find_tessdata", return_value="models"):
                self.assertFalse(scan_text(doc[0], "Normal text. " * 30))
            reader.assert_not_called()
            post.assert_not_called()

    def test_ocr_doi_cannot_link_existing_paper(self):
        self.make_pdf("Sample", image=True)
        text = "River Study Methods\nA. Example\nDOI: 10.1234/example"
        with patch("core.local_ocr.scan_text", return_value=text), patch("core.resolver.resolve_doi") as lookup:
            meta = extract_metadata_from_pdf(str(self.path))
            self.assertIn("doi", meta["ocr_fields"])
            self.assertEqual(meta["doi"], "10.1234/example")
            fields, status = _paper_metadata(meta, self.path.name, lambda doi: {"title": meta["title"]})
            self.assertEqual((fields["doi"], status), (None, "needs_review"))
            lookup.assert_not_called()

    def test_scanned_conference_heading_and_chinese_wrapped_title(self):
        text = ("2023 IEEE International Conference on\nUrban Parks (ICUP)\nMay 1-5, 2023, Rome\n"
                "Spatial Surveys of\n.\nCommunity Gardens*\nA. Example\nAbstract")
        self.assertEqual(extract_title_from_ocr(text), "Spatial Surveys of Community Gardens")
        self.assertEqual(extract_authors_from_ocr(text), "A. Example")
        chinese = ("示例刊物: 数据科学\n第19 卷\n第4\n期: 23-31\n"
                   "城市绿地: 分布规律和\n.\n7.\nsr.\n多年变化\n张某12，EF，李某12\n摘要")
        self.assertEqual(extract_title_from_ocr(chinese), "城市绿地：分布规律和多年变化")
        self.assertIsNone(extract_authors_from_ocr(chinese))
        self.assertIsNone(extract_authors_from_ocr("城市绿地长期调查\n不同年份变化规律\n摘要"))

    @unittest.skipUnless(find_tessdata(""), "源码环境尚未准备中英文 OCR 语言包")
    def test_real_bitmap_local_ocr_even_with_cloud_configured(self):
        self.make_pdf("LOCAL TEST 2345", image=True)
        with patch("core.local_ocr.find_tessdata", return_value=find_tessdata("")), \
                patch("core.ocr.ocr_mode", return_value="cloud"), patch("requests.post") as send:
            meta = extract_metadata_from_pdf(str(self.path))
            self.assertTrue(meta.get("local_ocr"))
            self.assertIn("2345", meta["text"])
            self.assertIn("TEST", local_ocr_page(str(self.path)).upper())
            self.assertIn("[OCR Error]", local_ocr_page(str(self.path), 2))
            send.assert_not_called()
