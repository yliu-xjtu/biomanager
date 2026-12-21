import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import fitz

from core.funding_extract import extract_funding


class FundingExtractTests(unittest.TestCase):
    def read(self, *pages):
        with TemporaryDirectory() as directory:
            pdf = Path(directory) / "论文.pdf"
            with fitz.open() as doc:
                for text in pages:
                    page = doc.new_page()
                    if text:
                        font = "helv" if text.isascii() else "china-s"
                        page.insert_text((30, 40), text, fontsize=9, fontname=font)
                doc.save(pdf)
            return extract_funding(str(pdf))

    def test_ieee_footnote_and_late_acknowledgments_preserve_first_position(self):
        hits = self.read(
            "Abstract: Example.\nManuscript received June 12, 2023.\n"
            "This work was supported in part by the National Natural Science Foundation of China\n"
            "under Grants 62341234, 62012345, and U21B2018, and in part by the Province under Grant 2024-YFB-\n"
            "123456. (Corresponding author: A. Test.)",
            *(["Other content."] * 6),
            "VIII. ACKNOWLEDGEMENTS\nThe authors acknowledge funding from NSFC\n"
            "(Nos. u21b2018 and 62012345) and Horizon Europe (grant agreement No. 101119527)."
        )
        self.assertEqual([(hit.number, hit.page) for hit in hits], [
            ("62341234", 1), ("62012345", 1), ("U21B2018", 1),
            ("2024-YFB-123456", 1), ("101119527", 8),
        ])
        self.assertIn("Foundation of China", hits[0].excerpt)
        self.assertIn("Horizon Europe", hits[-1].excerpt)
        for hit in hits:
            self.assertIn(hit.number, hit.excerpt)
            self.assertLessEqual(len(hit.excerpt), 240)

    def test_chinese_and_full_width_numbers(self):
        hits = self.read(
            "基金项目：国家自然科学基金（批准号：６２１２３４５６、Ｕ２１Ｂ２０１８）；\n"
            "国家重点研发计划项目（２０２３ＹＦＢ４３１２０００）。\n"
            "收稿日期：2024-04-12  作者简介：某某某。", "",
            "致 谢\n感谢陕西省重点研发计划（2023–YBGY–053）资助。\n"
            "参 考 文 献\n[1] 基金项目：62222222")
        self.assertEqual([(hit.number, hit.page) for hit in hits], [
            ("62123456", 1), ("U21B2018", 1), ("2023YFB4312000", 1), ("2023-YBGY-053", 3),
        ])

    def test_no_false_positive_from_doi_dates_affiliations_references(self):
        self.assertEqual(self.read(
            "A grant-free method (77777777).\n"
            "Supported by the University, City 710049, China.\n"
            "Funding: 2023-2025 (2024-08-15) https://doi.org/10.1234/63516278.\n"
            "Funding: none. Article number: 23456789.\n"
            "DOI: 10.1109/TII.2025.1234567\n"
            "REFERENCES\n[1] Other investigations under grant 88888888.",
            "[2] Another title (grant 99999999)."
        ), [])

    def test_funding_section_after_references_and_long_excerpt(self):
        hit, = self.read(
            "References\n[1] Some cited grant 11111111.",
            "Funding\n" + "Other supporting organizations,\n" * 12 +
            "National Foundation (No.62342123).")
        self.assertEqual((hit.page, hit.number), (2, "62342123"))
        self.assertIn(hit.number, hit.excerpt)
        self.assertLessEqual(len(hit.excerpt), 240)

    def test_mixed_formats_do_not_truncate_identifiers_or_include_doi(self):
        hits = self.read(
            "National Key R&D Program of China (2024YFB4123012).\n"
            "Funding: 2024-1234 and UK EPSRC (EP/S005021/1),\n"
            "supported by the County under Award ABC-123.\n"
            "Grant: 10.1109/TII.2024.1234567.\n"
            "Funding: none, article number: 78787878.")
        self.assertEqual([h.number for h in hits], ["2024YFB4123012", "2024-1234", "EP/S005021/1", "ABC-123"])

    def test_no_text_is_not_a_negative_funding_result(self):
        with self.assertRaises(ValueError):
            self.read("", "2")
        self.assertEqual(self.read("No external funding."), [])

    def test_chinese_funding_marker_may_follow_the_number(self):
        hits = self.read("References to earlier methods appear in Table 2.",
                         "本研究由项目 A123 及课题 62341234 资助。其他项目 8989898。")
        self.assertEqual([hit.number for hit in hits], ["A123", "62341234"])
