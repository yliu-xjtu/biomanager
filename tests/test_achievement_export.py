"""直接检查 Excel 文件包，不需要本机安装 Excel 或读取用户资料。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from core.achievement_export import annual_counts, report_year, write_achievements

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def read_xml(book, name):
    return ElementTree.fromstring(book.read(f"xl/{name}.xml"))


def values(sheet):
    return {cell.get("r"): "".join(cell.itertext()) for cell in sheet.iter(_NS + "c")}


class AchievementExportTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder / "成果清单.xlsx"

    def test_papers_keep_order_and_identifiers_without_formulas_links_or_private_fields(self):
        formula = '=HYPERLINK("https://example.invalid/","click")'
        write_achievements(self.path, {0: [
            {"title": formula, "authors": "Lin Li; 王小明", "year": "2025", "doi": "https://doi.org/10.1234/abc",
                 "tag_names": ["示例", "+abc"], "bibtex_key": "@test", "volume": "002", "issue": "03", "pages": "1-9",
                 "publication_type": "conference", "notes": "不应出现", "abstract": "不应出现",
                 "file_path": "/不应出现/test.pdf", "url": "https://example.invalid/不应出现"},
            {"title": "第二篇", "authors": "张三", "year": 2024, "impact_factor": 5.1},
        ]})
        with ZipFile(self.path) as book:
            sheets = list(read_xml(book, "workbook").iter(_NS + "sheet"))
            self.assertEqual([s.get("name") for s in sheets], ["论文"])
            xml = read_xml(book, "worksheets/sheet1")
            cells = values(xml)
            self.assertEqual([cells[key] for key in ("A4", "B4", "C4", "D4", "F4", "G4", "H4", "I4")],
                             ["1", formula, "Lin Li; 王小明", "2025", "会议论文", "002", "03", "1-9"])
            self.assertEqual([cells[key] for key in ("K4", "M4", "A5", "B5", "L5")],
                             ["@test", "示例；+abc", "2", "第二篇", "5.1"])
            self.assertIsNone(xml.find(".//" + _NS + "f"))
            self.assertIsNone(xml.find(".//" + _NS + "hyperlink"))
            self.assertNotIn("不应出现".encode(), b"".join(book.read(p) for p in book.namelist()))
            self.assertEqual(xml.find(_NS + "autoFilter").get("ref"), "A3:M5")
            self.assertEqual(xml.find(".//" + _NS + "pane").get("topLeftCell"), "C4")
            self.assertEqual(xml.find(_NS + "pageSetup").get("orientation"), "landscape")

    def test_preview_shares_year_basis_and_category_order_with_workbook(self):
        self.assertEqual(report_year(1, {"grant_date": "20240229"}), 2024)
        self.assertEqual(report_year(2, {"development_date": "202306"}), 2023)
        self.assertEqual(report_year(2, {"development_date": "20230229"}), 0)
        article = {"year": 2024}
        patent = {"grant_date": "2025年1月2日", "application_date": "2023-06-01"}
        software = {"development_date": "2024/05/23"}
        self.assertEqual([report_year(tab, row) for tab, row in enumerate((article, patent, software))],
                         [2024, 2025, 2024])
        self.assertEqual(report_year(1, {"application_date": "2023-06-01"}), 0)
        self.assertEqual(annual_counts({0: [], 1: [], 2: []}), [])
        self.assertEqual(annual_counts({2: [software], 0: [article, {}], 1: [patent]}), [
            (2025, 0, 0, 1, 1), (2024, 1, 1, 0, 2), (0, 0, 1, 0, 1),
        ])
        self.assertEqual(annual_counts({0: [article]}), [(2024, 1, 1)])

    def test_summary_uses_grant_and_development_years_and_counts_unknowns(self):
        write_achievements(self.path, {
            2: [{"title": "兼容旧库", "registration_number": "00000000000000123", "development_date": "2024-04-03"}],
            1: [{"title": "装置", "patent_number": "ZL202110000001.2", "grant_number": "CN100000001B",
                     "application_date": "2022-03-01", "grant_date": "2025年1月1日"}, {"title": "无日期"}],
            0: [{"title": "文章", "year": 2024}],
        })
        with ZipFile(self.path) as book:
            self.assertEqual([s.get("name") for s in read_xml(book, "workbook").iter(_NS + "sheet")],
                             ["年度汇总", "软著", "专利", "论文"])
            stats, apps, patents = [values(read_xml(book, f"worksheets/sheet{i}")) for i in (1, 2, 3)]
            self.assertEqual([[stats[f"{col}{row}"] for col in "ABCDE"] for row in range(4, 8)], [
                ["2025", "0", "1", "0", "1"], ["2024", "1", "0", "1", "2"],
                ["年份未注明", "0", "1", "0", "1"], ["合计", "1", "2", "1", "4"],
            ])
            self.assertEqual([apps["B4"], apps["C4"]], ["兼容旧库", "00000000000000123"])
            self.assertEqual([patents["D4"], patents["E4"]], ["ZL202110000001.2", "CN100000001B"])

    def test_only_requested_categories_and_no_replacement_on_failure(self):
        write_achievements(self.path, {1: [{"title": "旧版"}]})
        write_achievements(self.path, {1: [{"title": "新版"}], 2: []})
        with ZipFile(self.path) as book:
            self.assertEqual([s.get("name") for s in read_xml(book, "workbook").iter(_NS + "sheet")],
                             ["年度汇总", "专利", "软著"])
            self.assertEqual(values(read_xml(book, "worksheets/sheet2"))["B4"], "新版")
        original = self.path.read_bytes()
        for groups in ({}, {0: []}, {5: [{}]}, {1: [{"title": "超" * 32768}]}):
            with self.assertRaises(ValueError):
                write_achievements(self.path, groups)
        with patch.object(Path, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            write_achievements(self.path, {0: [{}]})
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_non_excel_and_symlink_targets_are_protected(self):
        self.path.write_bytes(b"SQLite format 3\x00")
        for target in (self.path, self.path.with_suffix(".db"), self.path.with_suffix(".pdf")):
            with self.assertRaises(ValueError):
                write_achievements(target, {0: [{}]})
        self.assertEqual(self.path.read_bytes(), b"SQLite format 3\x00")
        link = self.folder / "alias.xlsx"
        try:
            link.symlink_to(self.path)
        except OSError:
            return
        with self.assertRaises(ValueError):
            write_achievements(link, {0: [{}]})
        self.assertTrue(link.is_symlink())
