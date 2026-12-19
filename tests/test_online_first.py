"""虚构网络首发模板，覆盖独立文本框、跨行和题录冲突。"""
import unittest

import fitz

from core.online_first import extract_online_first


class OnlineFirstTests(unittest.TestCase):
    def setUp(self):
        self.doc = fitz.open()
        self.addCleanup(self.doc.close)
        self.cover = self.doc.new_page(width=780, height=800)

    @staticmethod
    def put(page, y, text, x=28):
        page.insert_text((x, y), text, fontname="china-s", fontsize=10)

    def heading(self):
        self.put(self.cover, 90, "《示例学报》网络首发论文")

    def article(self, title="沿海城市雨量观测方法", doi=None):
        page = self.doc.new_page()
        self.put(page, 35, "第18卷 第6期")
        self.put(page, 70, "2024年6月")
        if doi:
            self.put(page, 100, "DOI:" + doi)
        self.put(page, 140, title)
        return page

    def test_cover_columns_and_wrapped_values_plus_print_header(self):
        self.heading()
        # 文本流按列写入，视觉上为「标签 值」。
        for y, label in ((140, "题  目"), (185, "作者"), (220, "收稿日期"), (240, "网络首发日期"),
                         (260, "引用格式")):
            self.put(self.cover, y, label + "：")
        for y, value in ((140, "沿海城市雨量"), (160, "观测方法"), (185, "王甲，林乙，"),
                         (203, "卫丙"), (220, "2022-02-24"), (240, "2023-07-05"),
                         (260, "王甲等．沿海城市雨量观测方法[J/OL]．示例学报．"),
                         (280, "https://link.cnki.net/urlid/00.0000.x.20230705.0000.000")):
            self.put(self.cover, y, value, 160)
        page = self.article()
        self.put(page, 230, "文章编号：1234-5678(2024)06-0000-00")
        self.assertEqual(extract_online_first(self.doc), {
            "title": "沿海城市雨量观测方法", "authors": "王甲; 林乙; 卫丙", "venue": "示例学报",
            "year": 2024, "volume": "18", "issue": "6",
            "url": "https://link.cnki.net/urlid/00.0000.x.20230705.0000.000",
        })

    def test_citation_can_supply_missing_title_and_byline(self):
        self.heading()
        self.put(self.cover, 160, "网络首发时间：2023年11月5日")
        self.put(self.cover, 190, "引用格式：刘甲，何乙．土壤含水量估计[J/OL]．示例学报．")
        self.put(self.cover, 210, "DOI：10.1234/EXAMPLE")
        self.put(self.cover, 270, "出版确认：示例文字。")
        self.put(self.cover, 330, "DOI:10.1234/other")
        self.assertEqual(extract_online_first(self.doc), {
            "title": "土壤含水量估计", "authors": "刘甲; 何乙", "venue": "示例学报",
            "year": 2023, "doi": "10.1234/example",
        })

    def test_next_page_must_match_and_date_must_be_valid(self):
        self.heading()
        self.put(self.cover, 140, "题名：沿海城市雨量观测方法")
        self.put(self.cover, 170, "收稿日期：2021-09-13")
        self.put(self.cover, 190, "网络首发日期：2022-02-30")
        self.article("不同文章的观测方法", "10.1234/other")
        self.assertEqual(extract_online_first(self.doc), {"title": "沿海城市雨量观测方法", "venue": "示例学报"})

    def test_conflicting_identifiers_do_not_bind(self):
        self.heading()
        self.put(self.cover, 140, "题名：沿海城市雨量观测方法")
        self.put(self.cover, 170, "DOI:10.1234/cover")
        self.article(doi="10.1234/body")
        data = extract_online_first(self.doc)
        self.assertTrue(data["doi_uncertain"])
        self.assertNotIn("doi", data)

    def test_repeated_cover_identifiers_and_truncated_link(self):
        self.heading()
        self.put(self.cover, 140, "题名：沿海城市雨量观测方法")
        self.put(self.cover, 170, "DOI:10.1234/first")
        self.put(self.cover, 190, "DOI:10.1234/second")
        self.put(self.cover, 210, "网络首发地址：https://link.cnki.net/urlid/11.0000.x.202308")
        data = extract_online_first(self.doc)
        self.assertTrue(data["doi_uncertain"])
        self.assertNotIn("doi", data)
        self.assertNotIn("url", data)

    def test_article_page_count_excludes_cover(self):
        self.heading()
        self.put(self.cover, 140, "题名：沿海城市雨量观测方法")
        self.put(self.cover, 190, "网络首发日期：2023-10-02")
        page = self.article(doi="10.1234/real")
        self.put(page, 200, "文章编号：1234-5678(2024)06-0031-03")
        self.doc.new_page()
        self.doc.new_page()
        data = extract_online_first(self.doc)
        self.assertEqual((data["pages"], data["doi"]), ("31-33", "10.1234/real"))

    def test_reject_template_and_unrelated_content(self):
        self.put(self.cover, 300, "作者：张三，李四")
        self.put(self.cover, 320, "网络首发日期：2024-06-05")
        self.assertEqual(extract_online_first(self.doc), {})
        self.heading()
        self.assertEqual(extract_online_first(self.doc), {"venue": "示例学报"})
