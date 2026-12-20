"""普通搜索复用当前标签页的快照，不打开文件或修改原始字段。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from db.database import Database
from ui.list_filter import ListFilter


class SearchTermsTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.db = Database(str(Path(folder) / "test.db"))
        self.first = self.db.upsert_paper(title="Cross–region rain forecasts", authors="West, Alice; 李 雷",
                                          venue="Weather Science", year=2025, doi="10.1234/Test-A",
                                          bibtex_key="West25")
        self.other = self.db.upsert_paper(title="Rain over land forecasts", authors="Alice West",
                                          venue="Weather Science", year=2024)
        self.db.set_paper_tags(self.first, ["重点项目", "课题 一"])
        self.db.set_paper_tags(self.other, ["重点项目"])
        self.db.update_paper(self.first, abstract="仅见于摘要", notes="仅见于笔记")
        for filename in ("正文.pdf", "Cafe\u0301 附录.pdf"):
            fid = self.db.upsert_pdf_file("隐藏目录/" + filename, filename, 10, 10)
            self.db.link_paper_pdf(self.first, fid)
        self.index = ListFilter(self.db, 0)

    def ids(self, query, tag=None, year=None):
        return {item["id"] for item in self.index.matching(query, tag, year)}

    def test_all_terms_can_match_different_fields_with_no_extra_queries(self):
        with patch.object(self.db, "get_connection", side_effect=AssertionError):
            self.assertEqual(self.index.tag_names[self.first], sorted(["重点项目", "课题 一"]))
            self.assertNotIn("tag_names", self.index.items[0])
            self.assertEqual(self.ids("WeSt   ２０２５　Weather 雨"), set())
            self.assertEqual(self.ids("WeSt   ２０２５　Weather 课题"), {self.first})
            self.assertEqual(self.ids("West25 “Café 附录” 正文.pdf 李雷"), {self.first})
            self.assertEqual(self.ids("rain alice", "重点项目", "2024"), {self.other})
            self.assertFalse(self.ids("rain 2024", "课题 一"))
            self.assertFalse(self.ids("alice", "重点项目", "2023"))
            self.assertEqual(self.ids("  \t  "), {self.first, self.other})
            for text in ("隐藏目录", "仅见于摘要", "仅见于笔记"):
                self.assertFalse(self.ids(text))

    def test_phrases_and_word_order(self):
        self.assertEqual(self.ids("forecasts RAIN"), {self.first, self.other})
        for text in ('"rain forecasts" weather', "重点 “Rain forecasts”", '＂rain   forecasts＂',
                     '＂rain forecasts', "cross-region", "CROSS‑REGION", "ＣＲＯＳＳ－ＲＥＧＩＯＮ"):
            with self.subTest(text=text):
                self.assertEqual(self.ids(text), {self.first})
        for text in ('"forecasts west"', '"正文.pdf café"', '"重点项目 课题"', '""'):
            self.assertFalse(self.ids(text))

    def test_names_and_doi_variants_do_not_edit_source(self):
        before = self.db.get_paper_by_id(self.first)
        for text in ('"Alice West"', "west, ALICE", '"West, Alice"', '“West，Alice”'):
            self.assertEqual(self.ids(text), {self.first, self.other})
        for text in ("DOI: 10.1234/test-A", "doi：10.1234/test‐a", "https://doi.org/10.1234/Test-A",
                     "alice http://dx.doi.org/10.1234/TEST-A"):
            self.assertEqual(self.ids(text), {self.first})
        self.assertEqual(self.db.get_paper_by_id(self.first), before)

    def test_quoted_author_variants_share_a_single_search_snapshot(self):
        from core.names import search_author_aliases

        self.db.update_paper(self.other, authors="A. West; Li, Ming")
        self.index = ListFilter(self.db, 0)
        with patch.object(self.db, "get_connection", side_effect=AssertionError), \
                patch("ui.list_filter.search_author_aliases", wraps=search_author_aliases) as aliases:
            self.assertEqual(self.ids(""), {self.first, self.other})
            aliases.assert_not_called()
            for text in ('"West, A."', '"Ming Li"', '"A West" "Li, Ming"', '"Ming Li" rain'):
                self.assertEqual(self.ids(text), {self.other})
            self.assertEqual(self.ids('"West Ming"'), set())
            self.assertEqual(aliases.call_count, len(self.index.items))

    def test_patent_numbers_dates_and_filename(self):
        pid = self.db.upsert_patent(title="用于监测的装置", inventors="张 甲;周乙",
                                    patent_number="ZL202410000001X", grant_number="ＣＮ １０００００００１ Ｂ",
                                    application_date="2024-03-01", grant_date="2026年2月",
                                    file_path=r"隐藏目录\授权证书.pdf")
        other = self.db.upsert_patent(title="其他装置", patent_number="ZL202410000002.X")
        self.db.set_patent_tags(pid, ["已归档"])
        self.index = ListFilter(self.db, 1)
        self.assertEqual(self.index.tag_names[other], [])
        for text in ("zl 2024 1 0000001.X", "ＺＬ２０２４１００００００１。Ｘ", "202410000001.x",
                     "CN100000001B", "CN 100 000 001 B", "周乙 2024 已归档", "发明 2026 张甲 授权证书.PDF"):
            with self.subTest(text=text):
                self.assertEqual(self.ids(text), {pid})
        self.assertFalse(self.ids("装置", year="2024"))
        self.assertEqual(self.ids("2024", year="2026"), {pid})
        self.assertFalse(self.ids("隐藏目录"))

    def test_software_version_registration_and_filename(self):
        sid = self.db.upsert_software(software_name="测试平台", copyright_holder="示例大学",
                                      version="v2.3", rights_scope="全部权利", development_date="2025-06-05",
                                      registration_number="2025SR00001", file_path="隐藏目录/副本.png")
        self.db.set_software_tags(sid, ["归档"])
        self.index = ListFilter(self.db, 2)
        self.assertEqual(self.ids("SR00001 大学 ｖ２．３ 2025 副本 归档 权利"), {sid})
        self.assertFalse(self.ids("隐藏目录"))
