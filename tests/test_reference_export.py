"""用临时库和模拟保存对话框核对各类导出，不读写真实文献。"""
import csv
import io
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMessageBox

from core.export import export_patents_csv, export_softwares_csv
from db.database import Database
from ui.reference_export import export_references, safe_target


class ReferenceExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(self.root / "library.txt"))
        self.window = QMainWindow()
        self.window.db = self.db
        self.addCleanup(self.window.deleteLater)
        self.save = self.enterContext(patch.object(QFileDialog, "getSaveFileName"))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.info = self.enterContext(patch.object(QMessageBox, "information"))
        self.records = [{"title": "Zulu", "id": 2}, {"title": "Alpha", "id": 1}]

    def test_export_all_formats_in_given_order_and_no_success_modal(self):
        # 按入库顺序的反序导出，用真实的临时库记录核对 BibTeX 键。
        ids = [self.db.upsert_paper(title=title) for title in ("Alpha", "Zulu")]
        self.records = [self.db.get_paper_by_id(pid) for pid in reversed(ids)]
        for mode, tab, suffix in (("ris", 0, ".ris"), ("bibtex", 0, ".bib"), ("gbt", 0, ".txt"),
                                  ("gbt", 1, ".txt"), ("gbt", 2, ".txt"),
                                  ("patents_csv", 1, ".csv"), ("softwares_csv", 2, ".csv")):
            with self.subTest(mode=mode, tab=tab):
                path = self.root / f"{mode}{tab}"
                self.save.return_value = (str(path), "")
                export_references(self.window, mode, tab, self.records)
                raw = path.with_suffix(suffix).read_bytes()
                content = raw.decode("utf-8-sig")
                self.assertLess(content.index("Zulu"), content.index("Alpha"))
                self.assertEqual(raw.startswith(b"\xef\xbb\xbf"), suffix == ".csv")
                self.assertIn("2", self.window.statusBar().currentMessage())
                if mode == "gbt":
                    export_references(self.window, "gbt_copy", tab, self.records)
                    self.assertEqual(self.app.clipboard().text(), content)
        self.save.assert_called()
        self.warning.assert_not_called()
        self.info.assert_not_called()

    def test_bibtex_rejects_missing_row_and_changed_key_before_writing(self):
        pid = self.db.upsert_paper(title="Alpha", bibtex_key="alpha")
        before = self.db.get_paper_by_id(pid)
        self.db.update_paper(pid, bibtex_key="corrected")
        for row in (before, dict(before, id=pid + 1)):
            with self.subTest(pid=row["id"]):
                self.warning.reset_mock()
                export_references(self.window, "bibtex", 0, [row])
                self.warning.assert_called_once()
                self.assertIn("引用键", self.warning.call_args.args[2])
                self.save.assert_not_called()

    def test_new_file_append_extension_and_existing_file_never_implicitly_overwritten(self):
        path = self.root / "out"
        saved = safe_target(self.db, path, ".xlsx")
        self.assertEqual(saved, path.with_suffix(".xlsx"))
        saved.write_bytes(b"untouched")
        with self.assertRaises(ValueError):
            safe_target(self.db, path, ".xlsx")
        with self.assertRaises(ValueError):
            safe_target(self.db, path.with_suffix(".db"), ".xlsx")
        self.assertEqual(saved.read_bytes(), b"untouched")

    def test_library_book_and_missing_attachments_cannot_be_export_targets(self):
        self.db.upsert_pdf_file("source.bib", "synthetic", 0, 0)
        self.db.upsert_patent(title="A", file_path=r"legacy\patent.csv")
        self.db.upsert_software(title="B", file_path=str(self.root / "software.xlsx"))
        (self.root / "source.bib").write_text("old", encoding="utf-8")
        (self.root / "legacy").mkdir()
        (self.root / "other.ris").write_bytes(b"SQLite format 3\0")
        for name in ("library.txt", "source.bib", "legacy/patent.csv", "software.xlsx", "other.ris"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                safe_target(self.db, self.root / name, Path(name).suffix)

    def test_links_are_not_replaced(self):
        path = self.root / "old.csv"
        alias = self.root / "alias.csv"
        path.write_bytes(b"original")
        try:
            alias.symlink_to(path)
        except OSError:
            self.skipTest("文件系统不支持符号链接")
        with self.assertRaises(ValueError):
            safe_target(self.db, alias, ".csv")
        self.assertTrue(alias.is_symlink())
        self.assertEqual(path.read_bytes(), b"original")

    def test_cancel_empty_and_wrong_type_leave_library_and_files_untouched(self):
        for mode, tab in (("bibtex", 1), ("ris", 2), ("patents_csv", 0), ("softwares_csv", 1)):
            export_references(self.window, mode, tab, self.records)
        export_references(self.window, "ris", 0, [])
        self.save.assert_not_called()
        self.assertEqual(self.info.call_count, 5)
        self.save.return_value = ("", "")
        export_references(self.window, "ris", 0, self.records)
        self.warning.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [Path(self.db.db_path)])

    def test_failed_write_keeps_existing_file_and_does_not_display_sensitive_details(self):
        path = self.root / "report.ris"
        path.write_bytes(b"old report")
        self.save.return_value = (str(path), "")
        before = set(self.root.iterdir())
        with patch.object(Path, "replace", side_effect=PermissionError("private")):
            export_references(self.window, "ris", 0, self.records)
        self.assertEqual(path.read_bytes(), b"old report")
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertNotIn("private", self.warning.call_args.args[2])

    def test_external_csv_text_is_never_a_spreadsheet_formula(self):
        for render in (export_patents_csv, export_softwares_csv):
            for text in ("=1+1", "+1", "-1", " \t@sum(A1)", "\r\n=3", "＝2+3"):
                data = render([{"title": text, "abstract": '1, "2"'}])
                row = next(csv.DictReader(io.StringIO(data)))
                self.assertEqual(row["title"], "'" + text)
                self.assertEqual(row["abstract"], '1, "2"')
