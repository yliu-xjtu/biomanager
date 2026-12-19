"""用空库、临时附件和离屏对话框对照年度汇总、复制与实际导出内容。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QLabel

from core.achievement_export import report_snapshot
from db.database import Database
from ui.achievement_report import AchievementReport


class AchievementReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.choose = self.enterContext(patch.object(QFileDialog, "getSaveFileName", return_value=("", "")))
        self.db = db = Database(str(self.root / "library.db"))
        first = db.upsert_paper(title="文章甲", authors="作者甲", year=2024)
        second = db.upsert_paper(title="文章乙", authors="作者乙", year=2025)
        db.upsert_paper(title="文章丙", year=2023)
        db.update_paper(first, notes="私人记录", abstract="私人摘要")
        db.set_paper_tags(first, ["项目甲", "论文专用"])
        db.set_paper_tags(second, ["项目乙"])
        patent = db.upsert_patent(title="装置", grant_date="2025年1月2日", application_date="2023-07-11",
                                  inventors="示例甲", file_path="证书附件.xlsx")
        db.set_patent_tags(patent, ["项目甲"])
        db.upsert_patent(title="未授权", application_date="2025-11-11")
        software = db.upsert_software(title="旧库软件", copyright_holder="学院", development_date="2024/03/04")
        db.set_software_tags(software, ["项目甲"])
        self.first, self.second = {"id": first}, {"id": second}

    def dialog(self, tab=0, visible=(), selected=(), dirty=False):
        view = AchievementReport(None, self.db, tab, visible, selected, dirty)
        self.addCleanup(view.deleteLater)
        self.addCleanup(view.close)
        view.show()
        self.app.processEvents()
        return view

    def test_empty_filter_never_implicitly_exports_the_library(self):
        view = self.dialog()
        self.assertEqual(view.scope.currentIndex(), 1)
        self.assertFalse(view.scope.model().item(0).isEnabled())
        self.assertEqual(view.detail.rowCount(), 0)
        self.assertFalse(view.save.isEnabled())
        self.assertFalse(view.copy.isEnabled())
        view.save.click()
        self.choose.assert_not_called()
        view.scope.setCurrentIndex(2)
        self.assertEqual(view.total, 6)
        self.assertTrue(view.save.isEnabled())
        self.assertTrue(view.copy.isEnabled())

    def test_snapshot_only_includes_public_fields_and_correct_category_tags(self):
        snap = report_snapshot(self.db)
        paper = snap[0][self.first["id"]]
        self.assertCountEqual(paper["tag_names"], ["项目甲", "论文专用"])
        self.assertEqual(snap[1][1]["tag_names"], ["项目甲"])
        self.assertEqual(snap[2][1]["tag_names"], ["项目甲"])
        for group in snap.values():
            for record in group.values():
                self.assertTrue({"file_path", "url", "notes", "abstract", "confidence"}.isdisjoint(record))
        self.assertEqual(self.db.get_paper_by_id(self.first["id"])["notes"], "私人记录")

    def test_selected_and_visible_order_are_independent_and_export_matches_the_preview(self):
        view = self.dialog(visible=[self.first, self.second], selected=[self.second, self.first], dirty=True)
        self.assertEqual(view.scope.currentIndex(), 0)
        self.assertTrue(any("未保存" in label.text() for label in view.findChildren(QLabel)))
        self.assertEqual([row[2] for row in view.detail.rows], ["文章乙", "文章甲"])
        view.scope.setCurrentIndex(1)
        self.assertEqual([row[2] for row in view.detail.rows], ["文章甲", "文章乙"])
        view.scope.setCurrentIndex(0)
        self.db.update_paper(self.second["id"], title="预览后的新标题")
        self.choose.return_value = (str(self.root / "论文清单"), "")
        view.save.click()
        self.assertEqual(view.output, self.root / "论文清单.xlsx")
        self.assertEqual(view.result(), QDialog.Accepted)
        with ZipFile(view.output) as book:
            self.assertNotIn("xl/worksheets/sheet2.xml", book.namelist())
            sheet = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
            values = {cell.get("r"): "".join(cell.itertext()) for cell in sheet.findall(".//{*}c")}
            self.assertEqual([values["B4"], values["B5"]], ["文章乙", "文章甲"])
            self.assertIn("项目乙", values["M4"])
            self.assertNotIn("私人", "".join(values.values()))
        self.assertEqual(self.db.get_paper_by_id(self.second["id"])["title"], "预览后的新标题")

    def test_combined_filters_and_tab_separated_copy(self):
        view = self.dialog()
        view.scope.setCurrentIndex(2)
        self.assertEqual(view.summary.rows[-2][1:], [0, 1, 0, 1])
        view.end.setCurrentText("2025")
        self.assertEqual(view.total, 5)
        view.start.setCurrentText("2024")
        view.tag.setCurrentText("项目甲")
        self.assertEqual(view.total, 3)
        self.assertEqual([row[2] for row in view.detail.rows], ["文章甲", "装置", "旧库软件"])
        self.assertEqual([row[3] for row in view.detail.rows], ["作者甲", "示例甲", "学院"])
        view.kinds[0].click()
        self.assertEqual(view.total, 2)
        view.copy.click()
        self.assertEqual(self.app.clipboard().text().splitlines(), [
            "年份\t专利\t软著\t合计", "2025\t1\t0\t1", "2024\t0\t1\t1", "合计\t1\t1\t2",
        ])
        view.kinds[1].click()
        view.kinds[2].click()
        self.assertFalse(view.save.isEnabled())
        self.assertFalse(view.copy.isEnabled())
        view.kinds[0].click()
        view.end.setCurrentText("2023")
        self.assertFalse(view.save.isEnabled())
        self.assertIn("年份", view.notice.text())

    def test_cancel_reserved_attachment_and_switched_database_do_not_write(self):
        view = self.dialog(tab=1, visible=[{"id": 1}])
        view.save.click()
        self.assertIsNone(view.output)
        self.assertTrue(view.isVisible())
        registered = self.root / "证书附件.xlsx"
        self.choose.return_value = (str(registered), "")
        view.save.click()
        self.assertFalse(registered.exists())
        self.assertIn("附件", view.notice.text())
        self.assertIsNone(view.output)
        self.assertTrue(view.isVisible())
        view.db = Database(str(self.root / "other.db"))
        path = self.root / "清单.xlsx"
        self.choose.return_value = (str(path), "")
        view.save.click()
        self.assertFalse(path.exists())
        self.assertIsNone(view.output)
        self.assertIn("文献库", view.notice.text())
        self.assertTrue(view.isVisible())
