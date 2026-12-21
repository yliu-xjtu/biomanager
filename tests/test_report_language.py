"""UI and exported captions follow the language, while the paper text stays intact."""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMessageBox

from core.i18n import language, set_language
from db.database import Database
from ui.main_window import (
    FulltextSearchDialog,
    JournalDistributionDialog,
    JournalImpactDialog,
    PaperDetailViewDialog,
    TypeDistributionDialog,
    YearlyStatsDialog,
)
from ui.type_chart import TypeChart


class ReportLanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "settings")))
        self.addCleanup(set_language, language())
        set_language("en")
        self.window = QMainWindow()
        self.addCleanup(self.window.deleteLater)
        self.window.db = db = Database(str(self.root / "demo.db"))
        db.upsert_paper(title="中文标题", authors="李明", year=2024, venue="中文期刊", publication_type="journal")
        self.window.paper_model = SimpleNamespace(_data=db.get_all_papers())
        self.window.patent_model = SimpleNamespace(_data=[])
        self.window.software_model = SimpleNamespace(_data=[])

    def test_english_statistics_and_markdown(self):
        impact = JournalImpactDialog(self.window)
        self.assertEqual(impact.table.horizontalHeaderItem(1).text(), "Impact factor")
        self.assertEqual(impact.table.item(0, 0).text(), "中文期刊")
        for report, expected in ((YearlyStatsDialog, "| Year | Papers | Share |"),
                                 (JournalDistributionDialog, "中文期刊"),
                                 (TypeDistributionDialog, "Software copyrights")):
            with self.subTest(report=report):
                dialog = report(self.window)
                path = self.root / (report.__name__ + ".md")
                with patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "")), \
                        patch.object(QMessageBox, "information"):
                    dialog._export_markdown()
                content = path.read_text(encoding="utf-8")
                self.assertIn(dialog.windowTitle(), content)
                self.assertIn(expected, content)
                self.assertNotIn("论文数", content)
                if report is TypeDistributionDialog:
                    self.assertIn(expected, dialog.findChild(TypeChart).accessibleDescription())

    def test_search_and_note_saving_do_not_translate_user_content(self):
        db = self.window.db
        search = FulltextSearchDialog(db, str(self.root), self.window)
        search.search_input.setText("Ming")
        search._do_search()
        self.assertIn("Search results", search.stats_label.text())
        detail = PaperDetailViewDialog(db, db.get_all_papers(), str(self.root), self.window)
        detail.show()
        self.assertIn("中文标题", detail.paper_list.item(0).text())
        self.assertEqual(detail.extract_abstract_btn.text(), "Extract from PDF")
        detail.notes_edit.setPlainText("中文笔记")
        detail.close()
        self.assertEqual(db.get_all_papers()[0]["notes"], "中文笔记")
