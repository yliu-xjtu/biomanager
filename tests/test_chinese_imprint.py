"""合成刊头、页码、收稿信息与引用说明，不依赖本地样本或任何在线服务。"""
import unittest

import fitz

from core.chinese_imprint import extract_chinese_imprint


class ChineseImprintTests(unittest.TestCase):
    def imprint(self, entries=(), *, footers=(), count=1):
        with fitz.open() as doc:
            for i in range(len(footers) or count):
                page = doc.new_page(width=600, height=800)
                if not i:
                    for y, text in entries:
                        page.insert_text((24, y), text, fontsize=9, fontname="china-s")
                if footers:
                    page.insert_text((24, 765), footers[i], fontsize=9, fontname="china-s")
            return extract_chinese_imprint(doc)

    def test_fullwidth_journal_code_uses_publication_not_received_date(self):
        data = self.imprint([
            (570, "收稿日期：2017年12月5日"),
            (30, "第１８卷第９期"),
            (55, "２０１８年９月"),
            (100, "文章编号：１２３４－５６７８（２０１８）０９－００３１－０３"),
        ], count=3)
        self.assertEqual(data, {"year": 2018, "volume": "18", "issue": "9", "pages": "31-33"})

    def test_code_only_never_infers_volume_or_unverified_last_page(self):
        data = self.imprint([(282, "文献标识码：A  文章编号：2345-6789(2018)04-0003-06")], count=4)
        self.assertEqual(data, {"year": 2018, "issue": "4"})

    def test_split_header_and_footer_use_only_own_citation(self):
        fields = self.imprint([
            (25, "示例学报"),
            (44, "2016 年"),
            (62, "第 27 卷"),
            (81, "第 3 期: 202-210"),
            (270, "摘要：某数据集 DOI: 10.1111/foreign"),
            (655, "引用格式：王小明等，示例学报，2016，27: 202-210，doi: 10."),
            (670, "9876/foo-2014-123"),
            (686, "Example Journal, 2016, 27: 202-210, doi: 10.9876/FOO-2014-123"),
        ])
        self.assertEqual(fields, {"year": 2016, "volume": "27", "issue": "3", "pages": "202-210",
                                  "doi": "10.9876/foo-2014-123"})

    def test_header_doi_may_appear_last_in_the_content_stream(self):
        fields = self.imprint([
            (130, "中文论文"),
            (175, "摘要：文献分析。"),
            (221, "研究案例中引用 10.9876/something"),
            (710, "参考文献"),
            (734, "DOI:10.1234/ref"),
            (21, "DOI：10.2222/Example.2020.0001"),
        ])
        self.assertEqual(fields, {"doi": "10.2222/example.2020.0001"})

    def test_conflict_refuses_to_choose_one_doi_or_issue(self):
        fields = self.imprint([
            (34, "样本期刊2019年第21卷第6期"),
            (65, "DOI：10.1234/one"),
            (126, "文章编号：2345-6789(2019)05-0015-08"),
            (680, "本文引用：示例，2019，DOI: 10.1234/two"),
        ])
        self.assertEqual(fields, {"year": 2019, "volume": "21", "doi_uncertain": True})

    def test_dois_in_abstract_and_references_are_excluded(self):
        fields = self.imprint([
            (30, "论文案例"),
            (48, "收稿日期：2024年6月"),
            (72, "摘要"),
            (100, "DOI: 10.1234/dataset"),
            (154, "自2020年开始"),
            (544, "参考文献"),
            (560, "引用格式：其他文章 DOI:10.1234/ref"),
        ])
        self.assertEqual(fields, {})

    def test_running_numbers_agree_on_first_second_and_last_pages(self):
        entries = [(75, "中文论文")]
        self.assertEqual(self.imprint(entries, footers=["45", "46·示例月刊", "47", "48"]), {"pages": "45-48"})
        self.assertEqual(self.imprint(entries, footers=["45", "47", "47", "48"]), {})
        self.assertEqual(self.imprint(entries, footers=["45", "46", "47", "49"]), {})
