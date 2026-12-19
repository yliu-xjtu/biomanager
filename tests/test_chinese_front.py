"""使用内存中的虚构期刊首页验证版式识别，不需要外部字体和联网。"""

import unittest

import fitz

from core.chinese_front import extract_chinese_front


class ChineseFrontTests(unittest.TestCase):
    def setUp(self):
        document = fitz.open()
        self.addCleanup(document.close)
        self.page = document.new_page()

    def put(self, y, text, size=9, x=60):
        self.page.insert_text((x, y), text, fontsize=size, fontname="china-s")

    def body(self):
        self.put(300, "摘 要 本项研究使用不同的观测数据和模拟方法来验证实验。")
        self.put(320, "研究团队对实验所用数据进行了系统的整理。")
        self.put(340, "分析过程同时考虑了观测时间与样本量。")
        self.put(360, "其中有两组数据包含潮汐变化信息。")

    def test_physical_order_wrapped_title_names_and_different_superscripts(self):
        self.put(740, "作者简介：张三，研究方向为潮汐变化和月相观测。")
        self.body()
        self.put(50, "星 空 实 验 学 报（自然版）")
        self.put(100, "基于月相的", 18)
        self.put(126, "潮汐变化特征分析", 18)
        self.put(150, "张 三１，王小明１，２*，", 12)
        self.put(170, "李四２", 12)
        self.put(192, "（海洋大学，自然观测研究院）")
        self.assertEqual(extract_chinese_front(self.page), {
            "title": "基于月相的潮汐变化特征分析",
            "authors": "张三; 王小明; 李四",
            "venue": "星空实验学报（自然版）",
        })

    def test_same_row_orders_horizontal_positions_and_excludes_affiliations(self):
        self.body()
        self.put(90, "月相与潮汐变化关系研究", 18)
        self.put(118, "２ 李华", 12, x=220)
        self.put(120, "蓝海明", 12, x=90)
        self.put(118, "１ 吴云", 12, x=145)
        self.put(145, "１．东城大学，２．东城实验中心")
        result = extract_chinese_front(self.page)
        self.assertEqual(result["authors"], "蓝海明; 吴云; 李华")
        self.assertNotIn("venue", result)

    def test_volume_and_issue_inline_or_separated_from_journal(self):
        for split in (True, False):
            with self.subTest(split=split), fitz.open() as document:
                self.page = document.new_page()
                self.body()
                name = "宇宙观察: 天体物理"
                issue = "２０２４ 年第 ５ 卷 第 １２ 期"
                if split:
                    self.put(56, name)
                    self.put(56, issue, x=230)
                else:
                    self.put(56, name + issue)
                self.put(74, "研究论文", 11)
                self.put(124, "空间模拟: 行星轨道的长期观测", 20)
                self.put(160, "赵路, 徐明*, 孙欣", 13)
                result = extract_chinese_front(self.page)
                self.assertEqual(result["title"], "空间模拟：行星轨道的长期观测")
                self.assertEqual(result["venue"], "宇宙观察：天体物理")
                self.assertEqual(result["authors"], "赵路; 徐明; 孙欣")

    def test_marked_names_compressed_with_affiliations_and_issue_footer(self):
        self.body()
        self.put(72, "不同湿度下的植物生长", 34)
        self.put(115, "观测结果分析", 33)
        self.put(145, "Observations of plants", 15)
        self.put(174, "★李小星青岛海洋大学", 11)
        self.put(196, "★张海青岛农科院", 11)
        self.put(219, "★孙晓，王东青岛海洋大学", 11)
        self.put(805, "自然观测·农业专刊")
        self.assertEqual(extract_chinese_front(self.page), {
            "title": "不同湿度下的植物生长观测结果分析",
            "authors": "李小星; 张海; 孙晓; 王东",
            "venue": "自然观测",
        })

    def test_ambiguous_affiliation_not_guessed(self):
        self.body()
        self.put(50, "自然观测学报")
        self.put(84, "月球轨道及观测方法", 20)
        self.put(113, "★李明长河工程大学", 13)
        result = extract_chinese_front(self.page)
        self.assertEqual(result["title"], "月球轨道及观测方法")
        self.assertNotIn("authors", result)

    def test_blank_body_references_and_non_chinese_do_not_trigger(self):
        self.assertEqual(extract_chinese_front(self.page), {})
        self.page.insert_text((50, 60), "Observations in the field", fontsize=20)
        self.page.insert_text((50, 100), "Abstract: seasonal variations", fontsize=11)
        self.put(135, "参考文献")
        self.put(161, "另一个大型项目的资料综述", 20)
        self.put(190, "张三，李四", 12)
        self.body()
        self.assertEqual(extract_chinese_front(self.page), {})

    def test_no_layout_contrast_does_not_override_text_extraction(self):
        self.put(60, "季节变化条件下的植被演化规律")
        self.put(86, "张三，李四")
        self.body()
        self.assertEqual(extract_chinese_front(self.page), {})
