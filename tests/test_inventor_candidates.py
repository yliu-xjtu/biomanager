"""用合成证书复现旧版扫描件的名单冲突。测试不依赖图片或网络。"""
import unittest
from unittest.mock import patch

from core.extractor import extract_certificate_info
from core.patent_fields import has_conflicting_numbers, inventor_candidates, parse

SAMPLE = """发明专利证书
发明名称：示例装置
发明人：甲某；乙某某；丙某
专利号：ZL202410000001.X
授权公告号：CN100000001B
申请日时发明人：丁某"""
NAMES = "甲某;乙某某;丙某"


class InventorCandidateTests(unittest.TestCase):
    def test_layout_tables_and_split_labels_keep_inventor_order(self):
        for text in [
            "发\n”明\n人：甲某；乙某某\n丙某\n专 利 号：ZL202410000001.X",
            "发 明 人\n甲某  乙某某  丙某\n申请日时发明人：丁某",
            "发明人\t甲某\t乙某某\t丙某\n专利权人：示例单位",
            ("<table><tr><th>发 明 人</th><td>甲某；乙某某<br/>丙某</td></tr>"
             "<tr><th>专利权人</th><td>示例单位</td></tr></table>"),
            ("| **设计人** | 甲某 | 乙某某 | 丙某 |\n| --- | --- | --- | --- |\n"
             "| 申请时设计人 | 丁某 |\n![](https://example.invalid/image.png)"),
            "发明人：甲某；乙\n某某；丙某\n专利权人：示例单位",
        ]:
            with self.subTest(text=text):
                self.assertEqual(parse(text)["inventors"], NAMES)
                self.assertEqual(inventor_candidates(text), (NAMES,))

    def test_multiple_reads_are_ranked_as_complete_lists_without_guessing(self):
        first = SAMPLE.replace("丙某", "丁某")
        second = SAMPLE.replace("乙某某", "戊某某")
        self.assertEqual(inventor_candidates(first, second, second),
                         ("甲某;戊某某;丙某", "甲某;乙某某;丁某"))
        duplicate = "发明人：甲某；乙某\n发明人：乙某；甲某"
        self.assertIsNone(parse(duplicate)["inventors"])
        self.assertEqual(inventor_candidates(duplicate), ("甲某;乙某", "乙某;甲某"))

    def test_missing_label_never_promotes_unconfirmed_names(self):
        missing = SAMPLE.replace("发明人：甲", "ZZ\nA\n人：甲")
        self.assertIsNone(parse(missing)["inventors"])
        self.assertEqual(inventor_candidates(missing), (NAMES,))
        for key in ("申请人", "申请日时发明人", "专利权人", "地址"):
            self.assertEqual(inventor_candidates(SAMPLE.replace("发明人：甲", key + "：甲")), ())

    def test_unrelated_certificates_never_share_candidates(self):
        for other in (SAMPLE.replace("202410000001.X", "202010000001.1"),
                      SAMPLE.replace("100000001B", "100000002B")):
            self.assertTrue(has_conflicting_numbers(SAMPLE + "\n国家知识产权局依照相关规定。\n" + other))
            self.assertEqual(inventor_candidates(SAMPLE, other), ())
        self.assertFalse(has_conflicting_numbers(SAMPLE + "\n专利号：ＺＬ 2024 1 0000001。ｘ"))
        self.assertTrue(has_conflicting_numbers("CN100000001B\nCN100000002B"))
        self.assertTrue(has_conflicting_numbers(SAMPLE + "\n专利号：ZL 2020 I 0000001·1"))

    def test_partial_page_still_contributes_to_review_but_not_automatic_import(self):
        with patch("core.local_ocr.local_ocr_page", return_value="发明人：甲某；戊某；丙某\n专利号：ZL202410000001.X"), \
                patch("core.patent_fields.read_form", return_value=SAMPLE):
            result = extract_certificate_info("sample.png")
        self.assertEqual(result["inventor_candidates"], (NAMES, "甲某;戊某;丙某"))
        self.assertIsNone(result["data"]["inventors"])
        self.assertIn("inventors", result["review_fields"])

    def test_ocr_number_supplement_never_clears_readable_pdf_names(self):
        partial = SAMPLE.replace("专利号：ZL202410000001.X", "")
        other = SAMPLE.replace("甲某", "戊某")
        with patch("core.extractor.extract_text_from_pdf", return_value=(partial, 1)), \
                patch("core.local_ocr.local_ocr_page", return_value=other):
            result = extract_certificate_info("sample.pdf")
        self.assertEqual(result["data"]["patent_number"], "ZL202410000001.X")
        self.assertEqual(result["data"]["inventors"], NAMES)
        self.assertEqual(result["inventor_candidates"], (NAMES, "戊某;乙某某;丙某"))
        self.assertNotIn("inventors", result["review_fields"])

    def test_conflict_survives_reread_and_does_not_lose_other_fields(self):
        with patch("core.local_ocr.local_ocr_page", return_value=SAMPLE.replace("乙某某", "乙某甲")), \
                patch("core.patent_fields.read_form", return_value=SAMPLE), \
                patch("core.patent_fields._read_region", return_value=SAMPLE) as reread:
            result = extract_certificate_info("sample.png")
        reread.assert_called_once()
        self.assertEqual(result["inventor_candidates"], (NAMES, "甲某;乙某甲;丙某"))
        self.assertEqual(result["review_fields"], ("inventors",))
        self.assertIsNone(result["data"]["inventors"])
        self.assertEqual(result["data"]["patent_number"], "ZL202410000001.X")

    def test_only_form_readable_and_reread_disagrees(self):
        with patch("core.local_ocr.local_ocr_page", return_value=SAMPLE.replace("发明人：甲", "ZZ\nA\n人：甲")), \
                patch("core.patent_fields.read_form", return_value=SAMPLE), \
                patch("core.patent_fields._read_region", return_value=SAMPLE.replace("丙某", "戊某")):
            result = extract_certificate_info("sample.png")
        self.assertEqual(result["inventor_candidates"], (NAMES, "甲某;乙某某;戊某"))
        self.assertIsNone(result["data"]["inventors"])
        self.assertIn("inventors", result["review_fields"])

    def test_consistent_reads_need_no_third_pass(self):
        with patch("core.local_ocr.local_ocr_page", return_value=SAMPLE), \
                patch("core.patent_fields.read_form", return_value=SAMPLE), \
                patch("core.patent_fields._read_region") as reread:
            result = extract_certificate_info("sample.png")
        reread.assert_not_called()
        self.assertEqual(result["inventor_candidates"], (NAMES,))
        self.assertEqual(result["data"]["inventors"], NAMES)
        self.assertNotIn("inventors", result["review_fields"])
