"""只用临时年度表和文献库验证影响因子的批量操作。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import xlsxwriter
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QInputDialog,
    QMessageBox,
)

from core.impact_update import (
    ANNUAL,
    HISTORICAL,
    Catalog,
    YearRequired,
    apply_updates,
    proposed,
    read_catalog,
)
from core.metadata import prepare_batch
from db.database import Database
from ui.impact_update import ImpactDialog, update_impact_factors
from ui.main_window import MainWindow


class ImpactUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
        self.db = Database(str(self.root / "example.db"))
        self.a = self.db.upsert_paper(title="Alpine", venue="IEEE TIFS", publication_type="journal")
        self.b = self.db.upsert_paper(title="Birch", venue="Nature", publication_type="journal")
        self.c = self.db.upsert_paper(title="Cherry", venue="Nature", publication_type="conference")
        self.csv = self.root / "annual.csv"
        self.csv.write_text("Journal name,2024 JIF\nIEEE Transactions on Information Forensics and Security,3.1\n"
                            "Nature,1.2", encoding="utf-8-sig")
        self.catalog = read_catalog(self.csv)

    def test_exact_match_preserves_source_year_backup_and_excludes_conferences(self):
        batch = prepare_batch(self.db, [self.a, self.b, self.c])
        self.catalog.save()
        backup = apply_updates(self.db, batch, Catalog.load())
        self.assertIsNone(Database(str(backup)).get_paper_by_id(self.a)["impact_factor"])
        paper = self.db.get_paper_by_id(self.a)
        self.assertEqual((paper["impact_factor"], paper["impact_factor_year"], paper["impact_factor_source"]),
                         (3.1, 2024, ANNUAL))
        self.assertEqual(self.db.get_paper_by_id(self.b)["impact_factor"], 1.2)
        self.assertIsNone(self.db.get_paper_by_id(self.c)["impact_factor"])
        for changed in ({"entry_type": "inproceedings"}, {"venue": "Nature Extras"}, {"publication_type": "other"}):
            self.assertIsNone(proposed(dict(batch.papers[0], **changed), self.catalog, True))

    def test_annual_table_rejects_different_year_and_conflicting_values(self):
        self.csv.write_text("期刊名称,影响因子,年度\n样刊,8.2,2023\n刊物,7.6,2024", encoding="gb18030")
        with self.assertRaisesRegex(ValueError, "多个年度"):
            read_catalog(self.csv)
        self.csv.write_text("JCR 报表\n期刊名称,影响因子\nTIFS,9.3\nIEEE TIFS,7.8\n样刊,0.0\n"
                            "无数值,<0.1\n其他,NaN\n", encoding="gb18030")
        with self.assertRaises(YearRequired):
            read_catalog(self.csv)
        self.assertEqual(read_catalog(self.csv, 2022), Catalog(2022, {"样刊": 0.0}))

    def test_excel_first_sheet_and_sparse_columns_skip_formula(self):
        p = self.root / "local.xlsx"
        with xlsxwriter.Workbook(p) as file:
            sheet = file.add_worksheet()
            sheet.write_row(2, 1, ["Journal", None, "5 Year JIF", "JIF", "JCR Year"])
            sheet.write_row(3, 1, ["Nature", None, 99.1, 3.4, 2024])
            sheet.write_row(4, 1, ["Other", None, 99.2, "=SUM(1,2)", 2024])
        self.assertEqual(read_catalog(p), Catalog(2024, {"nature": 3.4}))
        p.write_bytes(b"malformed")
        with self.assertRaisesRegex(ValueError, "CSV"):
            read_catalog(p)

    def test_historical_fill_only_and_no_downgrades(self):
        row = self.db.get_paper_by_id(self.b)
        self.assertEqual(proposed(row, None)[1:], (None, HISTORICAL))
        row.update(impact_factor=20)
        self.assertIsNone(proposed(row, None, True))
        self.assertIsNone(proposed(row, self.catalog))
        self.assertEqual(proposed(row, self.catalog, True), (1.2, 2024, ANNUAL))
        row.update(impact_factor_source=ANNUAL, impact_factor_year=2023)
        self.assertEqual(proposed(row, self.catalog), (1.2, 2024, ANNUAL))
        row.update(impact_factor_year=2025)
        self.assertIsNone(proposed(row, self.catalog, True))

    def test_stale_preview_and_backup_failure_prevent_partial_updates(self):
        original = prepare_batch(self.db, [self.a, self.b])
        self.db.update_paper(self.b, venue="Changed")
        with self.assertRaisesRegex(ValueError, "已变更"):
            apply_updates(self.db, original, self.catalog)
        self.assertFalse(list(self.root.glob("*before_impact*")))
        current = prepare_batch(self.db, [self.a])
        with patch("core.impact_update.safety_backup", side_effect=OSError), self.assertRaises(OSError):
            apply_updates(self.db, current, self.catalog)
        self.assertIsNone(self.db.get_paper_by_id(self.a)["impact_factor"])

    def test_import_and_scope_preserve_unsaved_text(self):
        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        warning = self.enterContext(patch.object(QMessageBox, "warning"))
        win = MainWindow(self.db, self.db.db_path)
        self.addCleanup(win.deleteLater)
        self.addCleanup(win.close)
        dialog = ImpactDialog(win, prepare_batch(self.db, [self.b]), "当前筛选 1 篇")
        self.addCleanup(dialog.deleteLater)
        self.csv.write_text("Journal name,JIF\nNature,1.2\nIEEE TIFS,3.1\n", encoding="utf-8-sig")
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(self.csv), "")), \
                patch.object(QInputDialog, "getInt", return_value=(2024, True)):
            dialog._import()
        self.assertEqual(dialog.source.currentData(), self.catalog)
        self.assertEqual(dialog.count, 1)
        dialog.reject()
        self.assertFalse(list(self.root.glob("*before_impact*")))
        win.search_edit.setText("Birch")
        win.paper_table_view.selectRow(0)
        win.detail_panel.title_edit.setText("尚未保存")
        with patch.object(ImpactDialog, "exec", return_value=QDialog.Accepted) as show:
            update_impact_factors(win)
            show.assert_not_called()
            self.assertEqual(win.detail_panel.title_edit.text(), "尚未保存")
            win.detail_panel.title_edit.setText("Birch")
            win.detail_panel.ocr_result.setPlainText("草稿")
            update_impact_factors(win)
            show.assert_called_once()
        warning.assert_not_called()
        self.assertEqual(win.detail_panel.ocr_result.toPlainText(), "草稿")
        self.assertEqual(win.detail_panel.impact_factor_edit.text(), "1.2")
        self.assertIsNone(self.db.get_paper_by_id(self.a)["impact_factor"])
        self.assertEqual(self.db.get_paper_by_id(self.b)["impact_factor_year"], 2024)

    def test_reports_group_by_indicator_year_and_source_and_exclude_conferences(self):
        from ui.main_window import JournalDistributionDialog, JournalImpactDialog

        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        for venue, year, factor in (("Nature", 2023, 0.0), ("nature", 2024, 3.8), ("Nature", 2024, 2.4)):
            pid = self.db.upsert_paper(title=str(factor), venue=venue, publication_type="journal")
            self.db.update_paper(pid, impact_factor=factor, impact_factor_source=ANNUAL, impact_factor_year=year)
        self.db.update_paper(self.b, impact_factor=2.4)
        win = MainWindow(self.db, self.db.db_path)
        self.addCleanup(win.deleteLater)
        self.addCleanup(win.close)
        impact = JournalImpactDialog(win)
        self.assertEqual(impact.table.rowCount(), 5)
        self.assertEqual(impact.table.item(0, 2).text(), "2024")
        distribution = JournalDistributionDialog(win)
        first = distribution.journal_data[0]
        self.assertEqual(first[1:3], ("4", "80.0%"))
        self.assertIn("0.0（2023", first[3])
        self.assertIn("3.8（2024", first[3])
        self.assertIn("2.4（待核实", first[3])
        self.assertIn("2.4（2024", first[3])
        self.assertEqual(distribution.total, 5)
        path = self.root / "report.md"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "")), \
                patch.object(QMessageBox, "information"):
            distribution._export_markdown()
        report = path.read_text(encoding="utf-8")
        self.assertIn(first[3].replace("\n", "<br>"), report)
        self.assertNotIn("平均", report)
