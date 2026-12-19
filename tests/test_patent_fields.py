"""公开测试只用虚构的证书文本，不依赖网络或 OCR 模型。"""
import unittest
from unittest.mock import patch

from core.extractor import (
    extract_certificate_info,
    extract_patent_info_from_text,
    is_patent_certificate,
    validate_patent_number,
)
from core.patent_fields import reconcile

CERTIFICATE = """证书号第0000000号
发 明 专 利 证 书
发 明 名 称 ：一种水温变化的记录方法、
装置及存储介质
专 利 权 人：示例大学；示例研究院
地
址：000000 示例省
发
明
人：张国明；李小雨；
汪某
专
利
号：ＺＬ 2020 1 0000001。ｘ
授权公告号：CN 100000001 B
专利申请日：2020 年 02 月 29 日
授权公告日：2021 年 10 月 05 日
申请日时申请人：另一机构
申请日时发明人：甲乙
国家知识产权局依照相关规定授予专利权。
申请日：2023年12月22日
专利权人的姓名或名称、国籍、地址变更等事项记载在专利登记簿上。
"""


class PatentFieldTests(unittest.TestCase):
    def test_byline_breaks_and_unseparated_names(self):
        text = CERTIFICATE.replace("张国明；李小雨；\n汪某", "张国明；李小雨\n吕某；汪某")
        self.assertEqual(extract_patent_info_from_text(text)["inventors"], "张国明;李小雨;吕某;汪某")
        with patch("core.extractor.extract_text_from_pdf", return_value=(text.replace("雨\n吕", "雨吕"), 1)):
            doc = extract_certificate_info("sample.pdf")
        self.assertIsNone(doc["data"]["inventors"])
        self.assertIn("inventors", doc["review_fields"])

    def test_wrapped_title_and_current_rights_separate_from_original_applicant(self):
        self.assertTrue(is_patent_certificate(CERTIFICATE))
        values = extract_patent_info_from_text(CERTIFICATE)
        self.assertEqual(values, dict(
            title="一种水温变化的记录方法、装置及存储介质", patent_type="发明",
            inventors="张国明;李小雨;汪某", patentee="示例大学;示例研究院",
            grant_number="CN100000001B", patent_number="ZL202010000001.X",
            grant_date="2021年10月05日", application_date="2020年02月29日",
        ))
        self.assertTrue(validate_patent_number(values["patent_number"])[0])
        with patch("core.extractor.extract_text_from_pdf", return_value=(CERTIFICATE, 1)), \
                patch("core.local_ocr.local_ocr_page") as ocr:
            doc = extract_certificate_info("certificate.pdf")
        ocr.assert_not_called()
        self.assertEqual(doc["data"], values)
        self.assertEqual(doc["extraction_method"], "pdf_text")

    def test_scan_recognizes_displaced_punctuation_and_split_numbers(self):
        fields = extract_patent_info_from_text(
            "发 明\n名称: 一种杯子\n发”明\n人: 张国明; 李小雨"
            "\n专 Fl 号:ZL 2020\n1 0000001X\n专利申请日2020 年 4 月 8 日"
            "\n专 利 权 人: 示例大学\n地 址: 000000"
            "\n授权公告日,2022年09月10日 授权公告\n号;CN 100000001 B"
        )
        self.assertEqual(fields["title"], "一种杯子")
        self.assertEqual(fields["inventors"], "张国明;李小雨")
        self.assertEqual(fields["grant_number"], "CN100000001B")
        self.assertEqual(fields["patent_number"], "ZL202010000001.X")
        self.assertEqual(fields["application_date"], "2020年4月8日")
        self.assertEqual(fields["grant_date"], "2022年09月10日")

    def test_legal_footer_and_unlabelled_names_never_fill_fields(self):
        text = ("证书号第1000001号\n发明名称：示例仪器\n专利号: ZL 2020 1 0000001.X"
                "\n申请日时申请人: 示例企业；另一企业\n申请日时发明人: 张三;李四"
                "\n专利权人的姓名或名称和地址在登记簿记载。")
        values = extract_patent_info_from_text(text)
        self.assertFalse(values["patentee"])
        self.assertFalse(values["inventors"])
        self.assertIsNone(values["grant_number"])
        self.assertFalse(is_patent_certificate("论文讨论发明人和申请日，随后介绍专利号。"))

    def test_invalid_dates_and_uncertain_identifiers_are_not_repaired_by_guessing(self):
        values = extract_patent_info_from_text(
            "专利号:ZL202010000001.X\n专利号:ZL202010000002.3\n"
            "授权公告号:CN100000001A\n申请日：2021-02-29 授权公告日，2022年12月254"
        )
        for key in ("application_date", "grant_date", "grant_number", "patent_number"):
            self.assertIsNone(values[key])

    def test_claimant_and_designer_not_taken_from_history(self):
        values = extract_patent_info_from_text(
            "外观设计专利证书\n外观设计名称:展示柜\n设计人:丁某\n专利权人:示例公司"
            "\n授权公告号:CN 300000001 S\n申请日时设计人:吴某"
        )
        self.assertEqual(values["title"], "展示柜")
        self.assertEqual(values["patent_type"], "外观设计")
        self.assertEqual(values["grant_number"], "CN300000001S")
        self.assertEqual(values["inventors"], "丁某")

    def test_secondary_read_fills_verified_gaps_but_disputed_names_need_review(self):
        first = CERTIFICATE.replace("专 利 权 人", "字迹不清").replace("张国明", "张国名")
        with patch("core.local_ocr.local_ocr_page", return_value=first), \
                patch("core.patent_fields.read_form", return_value=CERTIFICATE), \
                patch("requests.post") as post:
            result = extract_certificate_info("image.tif")
        post.assert_not_called()
        self.assertEqual(result["type"], "patent")
        self.assertEqual(result["extraction_method"], "ocr")
        self.assertEqual(result["data"]["patentee"], "示例大学;示例研究院")
        self.assertIn("inventors", result["review_fields"])
        self.assertIsNone(result["data"]["inventors"])

    def test_identifier_conflict_or_no_match_blocks_ocr_supplement(self):
        first = extract_patent_info_from_text(CERTIFICATE)
        first["patentee"] = None
        second = extract_patent_info_from_text(CERTIFICATE)
        second["grant_number"] = "CN100000002B"
        values, conflicts = reconcile(first, second)
        self.assertEqual(conflicts, ("grant_number",))
        self.assertIsNone(values["patentee"])
        self.assertIsNone(values["grant_number"])
        second.update(grant_number=None, patent_number=None)
        self.assertIsNone(reconcile(first, second)[0]["patentee"])

    def test_defective_ocr_does_not_replace_readable_pdf_values(self):
        partial = CERTIFICATE.replace("授权公告号：CN 100000001 B", "")
        alternate = CERTIFICATE.replace("张国明", "张国名")
        with patch("core.extractor.extract_text_from_pdf", return_value=(partial, 1)), \
                patch("core.local_ocr.local_ocr_page", return_value=alternate):
            result = extract_certificate_info("partial.pdf")
        self.assertEqual(result["data"]["inventors"], "张国明;李小雨;汪某")
        self.assertEqual(result["data"]["grant_number"], "CN100000001B")
        self.assertEqual(result["extraction_method"], "pdf+ocr")
