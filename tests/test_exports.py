"""Offline citation exports and the clipboard actions of the Qt main window."""

import csv
import io
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from core.bibtex import export_bibtex, export_gbt7714
from core.export import export_patents_csv, export_ris, export_softwares_csv
from db.database import Database
from ui.main_window import MainWindow


class ExportTests(unittest.TestCase):
    def test_gbt_accepts_crossref_names_initials_and_given_name_first(self):
        for author in ("Liu, Yang", "Yang Liu", "LIU Y.", "Liu Y."):
            with self.subTest(author=author):
                self.assertEqual(export_gbt7714([dict(authors=author)]), "LIU Y.")

    def test_ris_has_one_complete_record_per_paper(self):
        self.assertEqual(export_ris([]), "")
        records = export_ris([
            dict(title="First\narticle", authors="Liu, Yang；李明", pages="11--17"),
            dict(title="Second", entry_type="inproceedings", venue="Conf", pages="21–23"),
        ]).strip().split("\n\n")
        self.assertEqual(records[0].splitlines(), [
            "TY  - JOUR", "TI  - First article", "AU  - Liu, Yang", "AU  - 李明",
            "SP  - 11", "EP  - 17", "ER  -",
        ])
        self.assertEqual(records[1].splitlines(), [
            "TY  - CPAPER", "TI  - Second", "T2  - Conf", "SP  - 21", "EP  - 23", "ER  -",
        ])

    def test_bibtex_reserves_existing_keys_without_editing_the_library(self):
        papers = [
            dict(bibtex_key="Liu", authors="Liu, Yang；John Smith; 李明", venue="Journal"),
            dict(bibtex_key="liu", entry_type="inproceedings", venue="Conf", pages="12-15"),
            dict(bibtex_key="liu_2"), dict(bibtex_key=""), dict(bibtex_key=None),
        ]
        text = export_bibtex(papers)
        self.assertEqual(re.findall(r"@\w+\{([^,]+),", text),
                         ["Liu", "liu_3", "liu_2", "unknown0000", "unknown0000_2"])
        self.assertEqual(papers[1]["bibtex_key"], "liu")
        self.assertIn("author = {Liu, Yang and Smith, John and 李明}", text)
        self.assertIn("journal = {Journal}", text)
        self.assertIn("booktitle = {Conf}", text)
        self.assertIn("pages = {12--15}", text)

    def test_certificate_csv_includes_grant_number_and_legacy_names(self):
        patents = export_patents_csv([dict(title="测试", grant_number="CN123B")])
        software = export_softwares_csv([dict(software_name="甲,乙", title=None)])
        self.assertEqual(next(csv.DictReader(io.StringIO(patents)))["grant_number"], "CN123B")
        self.assertEqual(next(csv.DictReader(io.StringIO(software)))["title"], "甲,乙")

    def test_selected_export_and_copy_actions(self):
        app = QApplication.instance() or QApplication([])
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db = Database(str(Path(directory.name) / "library.db"))
        db.upsert_paper(title="论文甲", authors="Yang Liu；张三", year=2026)
        db.upsert_paper(title="论文乙", authors="Liu, Yang；张三", year=2025)
        db.upsert_patent(title="专利甲")
        db.upsert_software(title="软著甲")
        window = MainWindow(db, db.db_path)
        self.addCleanup(window.close)
        window.show()
        window.activateWindow()
        table = window.paper_table_view
        table.setFocus()
        app.processEvents()
        table.selectRow(0)
        paper = window.paper_model.get_paper_at(0)
        expected = export_gbt7714([paper])
        self.assertIn("LIU Y, 张三.", expected)
        app.clipboard().clear()
        QTest.keyClick(table, Qt.Key_C, Qt.ControlModifier)
        self.assertEqual(app.clipboard().text(), expected)
        app.clipboard().clear()
        window._context_copy_citation(table, window.paper_model)
        self.assertEqual(app.clipboard().text(), expected)

        path = Path(directory.name) / "selected.ris"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "")), \
                patch.object(QMessageBox, "information"):
            window._export("ris")
        self.assertEqual(path.read_text(encoding="utf-8"), export_ris([paper]))
        for tab, kind, expected in [(1, "patent", "专利甲"), (2, "software", "软著甲")]:
            window.tab_widget.setCurrentIndex(tab)
            table = getattr(window, kind + "_table_view")
            table.selectRow(0)
            window._context_copy_title(table, table.model(), kind)
            self.assertEqual(app.clipboard().text(), expected)
