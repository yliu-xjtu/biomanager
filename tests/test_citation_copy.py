"""以虚构题录检查复制格式、文献身份和本地 PDF 剪贴板。"""
import os
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMenu, QMessageBox

from core.bibtex import export_bibtex, export_gbt7714, export_ieee
from db.database import Database
from ui.reference_export import export_references


class CitationStyleTests(unittest.TestCase):
    def test_gbt_journal_and_proceedings(self):
        paper = {"title": "实验", "authors": "杨甲；李乙；陈丙；王丁", "year": 2025, "venue": "测试学报",
                 "volume": 20, "issue": "3", "pages": "17--20", "doi": "https://doi.org/10.1234/abc"}
        event = {"title": "Example", "entry_type": "inproceedings", "venue": "Proc. Example",
                 "authors": "Amy Ann Wu; Liu, Fang; LI Q.; John Smith", "year": 2026, "pages": "1–6"}
        self.assertEqual(export_gbt7714([paper, event]), (
            "杨甲, 李乙, 陈丙, 等. 实验[J]. 测试学报, 2025, 20(3): 17-20. DOI: 10.1234/abc.\n\n"
            "WU A A, LIU F, LI Q, et al. Example[C]//Proc. Example, 2026: 1-6."
        ))

    def test_ieee_uses_byline_order_and_distinguishes_conferences(self):
        paper = {"title": "Example", "authors": "Amy Ann Wu; Liu, Fang", "year": 2025, "venue": "Journal",
                 "volume": 7, "issue": 2, "pages": "1-3", "doi": "doi:10.1234/abc"}
        event = {"title": "Event", "publication_type": "conference", "venue": "Example Conf.",
                 "authors": "陈乙; Li, A.; Wu, X.; 任甲; 刘乙; 高丙; 马丁", "year": 2026, "pages": "1--6"}
        self.assertEqual(export_ieee([paper, event]), (
            "[1] A. A. Wu and F. Liu, “Example,” Journal, vol. 7, no. 2, pp. 1–3, 2025, doi: 10.1234/abc.\n\n"
            "[2] 陈乙 et al., “Event,” in Example Conf., 2026, pp. 1–6."
        ))
        self.assertIn("@inproceedings", export_bibtex([event]))
        self.assertIn("booktitle = {Example Conf.}", export_bibtex([event]))

    def test_missing_fields_and_organization(self):
        paper = {"authors": "Example Research Group", "title": "Sample", "entry_type": "inproceedings"}
        self.assertEqual(export_gbt7714([paper]), "Example Research Group. Sample[C].")
        self.assertIn("author = {{Example Research Group}}", export_bibtex([paper]))

    def test_legacy_chinese_names_and_compound_surname(self):
        papers = [{"authors": "李明，王强，钱明，赵瑞", "title": "中文文章。"}, {"authors": "Jane van der Doe"}]
        self.assertEqual(export_gbt7714(papers), "李明, 王强, 钱明, 等. 中文文章[J].\n\nVAN DER DOE J.")

    def test_order_without_database(self):
        a = {"id": 3, "title": "B", "bibtex_key": "comp"}
        b = {"id": 4, "title": "A", "bibtex_key": "comp"}
        explicit = {"id": 5, "bibtex_key": "COMP_2"}
        forward = export_bibtex([a, b, explicit])
        reverse = export_bibtex([explicit, b, a])
        self.assertEqual(forward.split("\n\n"), reverse.split("\n\n")[::-1])
        self.assertIn("@article{comp_3,", forward)
        self.assertIn("@article{COMP_2,", forward)
        self.assertEqual(b["bibtex_key"], "comp")


class CitationCopyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
        self.db = Database(str(self.root / "test.db"))
        self.window = QMainWindow()
        self.window.db = self.db
        self.addCleanup(self.window.deleteLater)
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.clip = self.app.clipboard()
        self.clip.setText("untouched")
        self.addCleanup(self.clip.clear)

    def copy(self, mode, rows):
        export_references(self.window, mode, 0, rows)
        return self.clip.text()

    def test_export_and_copy_use_same_library_keys_even_for_one_selected_paper(self):
        for title, key in (("Z", "Doe"), ("A", "doe"), ("C", "doe_2")):
            self.db.upsert_paper(title=title, bibtex_key=key)
        a, b, c = sorted(self.db.get_all_papers(), key=lambda r: r["id"])
        target = self.root / "all.bib"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "")):
            export_references(self.window, "bibtex", 0, [c, b, a])
        text = target.read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"@article\{([^,]+)", text), ["doe_2", "doe_3", "Doe"])
        self.assertEqual(self.copy("bibtex_copy", [b]), text.split("\n\n")[1])
        self.assertEqual(self.copy("cite_copy", [b, a]), r"\cite{doe_3,Doe}")
        self.assertEqual(self.copy("ieee_copy", [b, a]), export_ieee([b, a]))
        self.assertEqual(self.db.get_paper_by_id(b["id"])["bibtex_key"], "doe")
        self.warning.assert_not_called()

    def test_collision_suffix_survives_removal_and_new_conflict(self):
        first = self.db.upsert_paper(title="First", bibtex_key="same")
        other = self.db.upsert_paper(title="Second", bibtex_key="same")
        row = self.db.get_paper_by_id(other)
        self.assertEqual(self.copy("cite_copy", [row]), r"\cite{same_2}")
        with self.db.connection() as conn:
            conn.execute("DELETE FROM papers WHERE id=?", (first,))
        self.assertEqual(self.copy("cite_copy", [row]), r"\cite{same_2}")
        new = self.db.upsert_paper(title="Third", bibtex_key="same_2")
        self.assertEqual(self.copy("cite_copy", [row, self.db.get_paper_by_id(new)]), r"\cite{same_2,same_2_2}")
        self.db.update_paper(other, bibtex_key="manual")
        self.clip.setText("old")
        self.assertEqual(self.copy("cite_copy", [row]), "old")
        self.assertEqual(self.copy("cite_copy", [self.db.get_paper_by_id(other)]), r"\cite{manual}")

    def test_doi_links_in_view_order_skip_duplicates_and_missing(self):
        rows = [{"doi": value} for value in ("doi:10.1234/a#b", "https://doi.org/10.1234/C",
                                            "invalid", "10.1234/c", None)]
        text = self.copy("doi_copy", rows)
        self.assertEqual(text, "https://doi.org/10.1234/a%23b\nhttps://doi.org/10.1234/C")
        self.assertIn("跳过 3", self.window.statusBar().currentMessage())
        self.assertEqual(self.copy("doi_copy", [{}]), text)

    def test_pdf_copy_uses_local_urls_only_and_keeps_originals(self):
        a = self.root / "sample #1.pdf"
        b = self.root / "原件.PDF"
        other = self.root / "其他.txt"
        for file in (a, b, other):
            file.write_bytes(b"test")
        paths = (a.name, "missing.pdf", str(b), a.name, str(other), "https://example.org/x.pdf",
                 "file:///temp/sample.pdf", "//server/docs/x.pdf", None)
        self.copy("pdf_copy", [{"file_path": raw} for raw in paths])
        mime = self.clip.mimeData()
        self.assertTrue(mime.hasUrls())
        self.assertEqual([Path(u.toLocalFile()) for u in mime.urls()], [a, b])
        self.assertEqual(a.read_bytes(), b"test")
        self.clip.setText("untouched")
        self.assertEqual(self.copy("pdf_copy", [{"file_path": "lost.pdf"}]), "untouched")
        self.warning.assert_not_called()

    def test_invalid_citation_key_keeps_clipboard(self):
        self.assertEqual(self.copy("cite_copy", [{"bibtex_key": "bad,key"}]), "untouched")
        self.warning.assert_called_once()

    def test_paper_more_copy_menu_targets_clicked_row(self):
        from ui.main_window import MainWindow

        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        self.db.upsert_paper(title="Other")
        pid = self.db.upsert_paper(title="Sample", bibtex_key="sample", doi="10.1234/example")
        file = self.root / "example.pdf"
        file.write_bytes(b"test")
        self.db.link_paper_pdf(pid, self.db.upsert_pdf_file(file.name, "synthetic", 4, 0))
        window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        window.show()
        self.app.processEvents()
        table = window.paper_table_view
        index = next(i for i, row in enumerate(window.paper_model._data) if row["id"] == pid)
        table.selectRow(1 - index)
        copied = {}
        clip = self.clip

        class Menu(QMenu):
            def exec(self, pos):
                sub = next(a.menu() for a in self.actions() if a.text() == "更多复制")
                for action in sub.actions():
                    action.trigger()
                    urls = clip.mimeData().urls()
                    copied[action.text()] = urls[0].toLocalFile() if urls else clip.text()

        with patch("ui.main_window.QMenu", Menu):
            window._show_context_menu(table.visualRect(window.paper_model.index(index, 1)).center(), "paper")
        self.assertEqual(copied["PDF 文件"], str(file))
        self.assertEqual(copied["DOI 链接"], "https://doi.org/10.1234/example")
        self.assertEqual(copied[r"LaTeX \cite{}"], r"\cite{sample}")
        self.assertIn("Sample", copied["IEEE 引用"])
        self.assertIn("@article{sample,", copied["BibTeX 条目"])
