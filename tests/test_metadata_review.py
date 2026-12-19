import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.doi import valid_doi
from core.metadata import apply_batch, clean_fields, prepare_batch, suggest
from db.backup import restore_backup, save_backup
from db.database import Database
from ui.main_window import MainWindow
from ui.metadata_dialog import MetadataDialog

TITLE = "Network telemetry for power system state estimation"
OTHER = "Designing a fault tolerant storage system"


class MetadataTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = Database(str(self.root / "库 #1.db"))
        self.a = self.db.upsert_paper(title=TITLE, authors="Liu, Yang", year=2024, venue="IEEE Trans. Power Syst.",
                                      bibtex_key="MyKey", source="manual", confidence=70, doi="10.1234/ABC")
        self.b = self.db.upsert_paper(title=OTHER, doi="10.1234/xyz")
        self.db.update_paper(self.a, impact_factor=2.375, notes="原笔记")
        self.db.set_paper_tags(self.a, ["原标签"])
        self.data = dict(title=TITLE, authors="Li, Ming", volume="2", year=2025, issue="3",
                         pages="21-37", doi="https://doi.org/10.1234/abc")
        self.batch = prepare_batch(self.db, [self.a, self.b, self.a])
        self.assertEqual(len(self.batch.papers), 2)

    def test_doi_and_field_validation(self):
        self.assertEqual(valid_doi(" DOI: 10.1234/A.(B)/C "), "10.1234/A.(B)/C")
        self.assertEqual(valid_doi("DOI： 10.1234/文献"), "10.1234/文献")
        self.assertEqual(valid_doi("doi.org/10.1234/abc"), "10.1234/abc")
        for bad in (None, 1, "10.123/a", "10.1234/ ", "10.1234/f oo", "10.1234/...", "10.1234/a\0b"):
            self.assertIsNone(valid_doi(bad))
        bad = dict(title="bad\x00input", authors=["ignored"], year="2O25", issue=False,
                   impact_factor=float("inf"), volume=3, pages="", doi="bad")
        self.assertEqual(clean_fields(bad, bad), {"volume": "3"})

    def test_import_and_manual_lookup_match_irregular_legacy_doi_without_prefix_collisions(self):
        for spelling in (" DOI : 10.1234/abC ", "10.1234/ABC\n", "https://doi.org/  10.1234/abc"):
            with self.db.connection() as conn:
                conn.execute("UPDATE papers SET doi=? WHERE id=?", (spelling, self.a))
            self.assertEqual(self.db.get_paper_by_doi("10.1234/abc")["id"], self.a)
            self.assertIsNone(self.db.get_paper_by_doi("10.1234/ab"))
            self.assertEqual(self.db.upsert_paper(doi="10.1234/abc", preserve_existing=True), self.a)
            with self.assertRaises(ValueError):
                self.db.update_paper(self.b, doi="10.1234/abc")

    def test_bibkey_uses_first_family_name_across_author_formats(self):
        from core.extractor import generate_bibtex_key
        for names in ("Liu, Yang; Zhao, Lei", "Yang Liu; Lei Zhao", "Yang Liu and Lei Zhao", "Liu, Yang；李明"):
            self.assertEqual(generate_bibtex_key({"authors": names, "year": 2025}, mode="short"), "liu2025")

    @patch("core.resolver.query_crossref_by_doi")
    def test_lookup_preserves_nonempty_fields_and_skips_mismatches(self, query):
        first = self.batch.papers[0]
        query.return_value = self.data
        result = suggest(first, "doi")
        self.assertEqual(result.defaults, {"issue", "pages", "volume"})
        self.assertEqual(set(result.values) - result.defaults, {"authors", "year"})
        for wrong in (dict(doi=None), dict(doi="10.1234/xyz"), dict(title=OTHER)):
            query.return_value = {**self.data, **wrong}
            self.assertEqual(suggest(first, "doi").values, {})
        self.assertEqual(suggest(dict(first, doi=None), "doi").values, {})
        self.assertEqual(query.call_count, 4)

    @patch("core.resolver.resolve_doi")
    def test_find_requires_a_verified_candidate(self, resolve):
        paper = dict(self.batch.papers[0], doi="")
        resolve.return_value = (None, 78, "review", self.data)
        self.assertFalse(suggest(paper, "find").values)
        resolve.return_value = ("10.1234/abc", 90, "auto", self.data)
        result = suggest(paper, "find")
        self.assertIn("doi", result.defaults)
        self.assertEqual(result.values["doi"], "10.1234/abc")
        self.assertNotIn("notes", resolve.call_args.args[0])

    def test_batch_restores_exact_values_and_leaves_unselected_fields_untouched(self):
        first, second = self.batch.papers
        updates = {self.a: {"year": 2025, "volume": "3"}, self.b: {"pages": "7"}}
        backup = apply_batch(self.db, self.batch, "doi", updates)
        self.assertIn("_before_metadata_", backup.name)
        for paper in (first, second):
            saved = self.db.get_paper_by_id(paper["id"])
            self.assertEqual(saved, {**paper, **updates[paper["id"]], "updated_at": saved["updated_at"]})
        self.assertEqual([t["name"] for t in self.db.get_paper_tags(self.a)], ["原标签"])
        restore_backup(self.db, backup)
        self.assertEqual(self.db.get_paper_by_id(self.a), first)
        self.assertEqual(self.db.get_paper_by_id(self.b), second)

    def test_batch_rejects_unknown_fields_targets_replaced_libraries_and_stale_rows(self):
        for updates in ({}, {self.a: {"notes": "bad"}}, {self.a: {"doi": "10.1234/X"}},
                        {self.b: {"title": "  "}}, {0: {"year": 2020}}):
            with self.assertRaises(ValueError):
                apply_batch(self.db, self.batch, "doi", updates)
        updates = {self.a: {"issue": "3"}, self.b: {"issue": "5"}}
        swap = self.root / "swap.db"
        save_backup(self.db, swap)
        swap.replace(self.db.db_path)
        with self.assertRaisesRegex(ValueError, "切换"):
            apply_batch(self.db, self.batch, "doi", updates)
        batch = prepare_batch(self.db, [self.a, self.b])
        self.db.update_paper(self.b, title="新题目")
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_batch(self.db, batch, "doi", updates)
        self.assertIsNone(self.db.get_paper_by_id(self.a)["issue"])
        self.assertFalse(list(self.root.glob("*before_metadata*")))

    def test_backup_failure_and_constraint_on_second_paper_leave_first_intact(self):
        updates = {self.a: {"issue": "3"}, self.b: {"issue": "3"}}
        with patch("db.maintenance.save_backup", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                apply_batch(self.db, self.batch, "doi", updates)
        self.assertFalse(list(self.root.glob("*before_metadata*")))
        with self.db.connection() as conn:
            conn.execute("CREATE UNIQUE INDEX single_issue ON papers(issue)")
        with self.assertRaises(sqlite3.IntegrityError):
            apply_batch(self.db, self.batch, "doi", updates)
        self.assertEqual(prepare_batch(self.db, [self.a, self.b]), self.batch)

    def test_write_lock_rechecks_new_doi_owner_before_binding(self):
        fields = dict(title=OTHER, doi="https://doi.org/10.1234/abc")
        pdf = dict(path="changed.pdf", sha256="f" * 64, size=5, mtime=2, parse_status="success")
        pid = self.db.save_import(pdf, fields=fields)
        self.assertNotEqual(pid, self.a)
        self.assertIsNone(self.db.get_paper_by_id(pid)["doi"])
        self.assertEqual(self.db.get_pdf_by_path(pdf["path"])["parse_status"], "needs_review")
        self.assertEqual(self.db.get_paper_by_id(self.a), self.batch.papers[0])


class MetadataUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = Database(str(self.root / "library.db"))
        self.a = self.db.upsert_paper(title=TITLE, authors="Liu, Yang", year=2024, doi="10.1234/a",
                                      bibtex_key="manualKey", venue="IEEE Trans. Power Syst.")
        self.b = self.db.upsert_paper(title=OTHER, year=2023, doi="10.1234/b")
        self.db.update_paper(self.a, impact_factor=3.126)
        with self.db.connection() as conn:
            conn.execute("UPDATE papers SET updated_at=1")
        self.window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)
        self.panel = self.window.detail_panel
        self.panel.load_paper(self.db.get_paper_by_id(self.a))
        for name in ("question", "information", "warning"):
            mock = patch.object(QMessageBox, name, return_value=QMessageBox.No)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)
        request = patch("core.resolver.make_request", side_effect=AssertionError("unexpected query"))
        request.start()
        self.addCleanup(request.stop)

    def finish(self, dialog):
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertIsNone(dialog.worker)

    def accept_defaults(self, dialog):
        self.finish(dialog)
        self.question.return_value = QMessageBox.Yes
        dialog.apply_button.click()
        return dialog.result()

    def test_single_lookup_previews_without_writing_then_explicit_save_preserves_key(self):
        p = self.panel
        p.authors_edit.setText("人工校正")
        candidate = {"year": 2025, "authors": "Other", "doi": "10.1234/a", "volume": "7"}
        with patch("core.resolver.query_crossref_by_doi", return_value=candidate), \
                patch.object(MetadataDialog, "exec", lambda d: self.accept_defaults(d)):
            p.doi_query_btn.click()
        self.assertEqual((p.volume_edit.text(), p.authors_edit.text(), p.year_edit.text()), ("7", "人工校正", "2024"))
        self.assertIsNone(self.db.get_paper_by_id(self.a)["volume"])
        p.save_btn.click()
        row = self.db.get_paper_by_id(self.a)
        self.assertEqual((row["volume"], row["authors"], row["bibtex_key"], row["impact_factor"]),
                         ("7", "人工校正", "manualKey", 3.126))
        self.assertEqual(row["publication_type"], "other")

    def test_find_doi_runs_on_current_form_and_refuses_an_existing_owner(self):
        p = self.panel
        p.doi_edit.clear()
        p.title_edit.setText("New manuscript title")
        candidate = dict(title="New manuscript title", doi="10.1234/b", volume="20")
        with patch("core.resolver.resolve_doi", return_value=("10.1234/b", 90, "auto", candidate)) as fetch, \
                patch.object(MetadataDialog, "exec", lambda d: self.accept_defaults(d)):
            p.doi_btn.click()
        self.assertEqual(fetch.call_args.args[0]["title"], "New manuscript title")
        self.assertFalse(p.doi_edit.text())
        self.assertFalse(p.volume_edit.text())
        self.assertIn("已属于", p.status_label.text())

    def test_ocr_never_overwrites_existing_or_manually_cleared_fields(self):
        p = self.panel
        p.year_edit.clear()
        p.parsed_data = {"title": TITLE, "authors": "Another", "year": 2001, "doi": "10.1234/b"}
        p._apply_ocr_result()
        self.assertEqual(p.doi_edit.text(), "10.1234/a")
        p.doi_edit.clear()
        p.parsed_data.pop("doi")
        p._apply_ocr_result()
        self.assertEqual(p.authors_edit.text(), "Liu, Yang")
        self.assertFalse(p.year_edit.text())

    def test_model_parsing_cannot_bypass_ocr_doi_conflict(self):
        p = self.panel
        p.load_paper(self.db.get_paper_by_id(self.b))
        p.ocr_result.setPlainText("DOI: 10.1234/a")
        with patch.object(p, "_confirm_llm", return_value={"use_llm": True}), \
                patch("core.llm_parser.parse_with_llm", return_value={"authors": "Another"}) as parse:
            p._parse_manual_text()
        parse.assert_called_once()
        self.assertFalse(p.authors_edit.text())
        self.assertIn("不符", p.status_label.text())

    def test_separately_edited_notes_survive_a_title_save(self):
        self.panel.title_edit.setText("New title")
        self.db.update_paper(self.a, notes="另一个窗口新写的笔记")
        self.panel.save_btn.click()
        paper = self.db.get_paper_by_id(self.a)
        self.assertEqual((paper["title"], paper["notes"]), ("New title", "另一个窗口新写的笔记"))

    def test_invalid_year_and_duplicate_doi_never_save_partial_tag_edits(self):
        p = self.panel
        p.tag_edit.setText("未保存")
        p.title_edit.setText("改了题目")
        p.year_edit.setText("20X5")
        p.save_btn.click()
        self.assertIn("年份", p.status_label.text())
        p.year_edit.setText("2025")
        p.doi_edit.setText("doi: 10.1234/B")
        p.save_btn.click()
        self.assertIn("DOI", p.status_label.text())
        self.assertFalse(self.db.get_paper_tags(self.a))
        self.assertEqual(self.db.get_paper_by_id(self.a)["title"], TITLE)

    def test_context_tag_then_save_and_concurrent_edit_protection(self):
        p = self.panel
        self.db.set_paper_tags(self.a, ["菜单标签"])
        self.window._refresh_paper_tags()
        self.assertEqual(p.tag_edit.text(), "菜单标签")
        p.pages_edit.setText("5-16")
        p.save_btn.click()
        self.assertEqual(self.db.get_paper_by_id(self.a)["pages"], "5-16")
        self.db.update_paper(self.a, title="外部修改")
        p.title_edit.setText("本地未保存")
        p.save_btn.click()
        self.assertIn("修改", p.status_label.text())
        self.assertEqual(self.db.get_paper_by_id(self.a)["title"], "外部修改")

    def test_format_batch_and_immediate_further_edit(self):
        def select(dialog):
            self.finish(dialog)
            self.assertEqual(dialog.updates, {})
            dialog.select_format.click()
            self.question.return_value = QMessageBox.Yes
            dialog.apply_button.click()
            return dialog.result()
        self.panel.ocr_result.setPlainText("OCR 草稿")
        with patch.object(MetadataDialog, "exec", select):
            self.window._review_paper_names()
        self.assertTrue(self.panel.venue_edit.text().startswith("IEEE Transactions"))
        self.assertEqual(self.panel.ocr_result.toPlainText(), "OCR 草稿")
        self.panel.pages_edit.setText("1-7")
        self.panel.save_btn.click()
        self.assertEqual(self.db.get_paper_by_id(self.a)["pages"], "1-7")
        self.assertEqual(len(list(self.root.glob("*before_metadata*"))), 1)

    def test_batch_skips_unsaved_edits_and_updates_only_other_selection(self):
        p = self.panel
        p.set_selected_papers(self.db.get_all_papers())
        p.title_edit.setText("待保存")
        with patch("core.resolver.query_crossref_by_doi", return_value={"doi": "10.1234/b", "pages": "2-6"}) as call, \
                patch.object(MetadataDialog, "exec", lambda d: self.accept_defaults(d)):
            p.doi_update_all_btn.click()
        call.assert_called_once_with("10.1234/b")
        self.assertEqual(p.title_edit.text(), "待保存")
        self.assertEqual(self.db.get_paper_by_id(self.b)["pages"], "2-6")
        self.assertIsNone(self.db.get_paper_by_id(self.a)["pages"])

    def test_failed_query_and_manual_replacement_require_confirmation(self):
        batch = prepare_batch(self.db, [self.a, self.b])
        with patch("core.resolver.query_crossref_by_doi", side_effect=[
                {"doi": "10.1234/a", "year": 2025, "pages": "4-9"}, OSError("offline")]):
            dialog = MetadataDialog("doi", db=self.db, batch=batch)
            self.finish(dialog)
        self.addCleanup(dialog.close)
        self.assertIn("offline", dialog.results[1].note)
        self.assertEqual(dialog.updates, {self.a: {"pages": "4-9"}})
        dialog.table.item(0, 0).setCheckState(Qt.Checked)
        dialog.list.setCurrentRow(1)
        dialog.list.setCurrentRow(0)
        self.assertEqual(dialog.updates[self.a]["year"], 2025)
        dialog.apply_button.click()
        self.assertEqual(self.question.call_args.args[-1], QMessageBox.No)
        self.assertFalse(list(self.root.glob("*before_metadata*")))
        dialog.reset.click()
        self.assertEqual(dialog.updates, {self.a: {"pages": "4-9"}})
        self.question.return_value = QMessageBox.Yes
        dialog.apply_button.click()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(self.db.get_paper_by_id(self.a)["year"], 2024)

    def test_existing_if_and_bibkey_not_preselected(self):
        with patch("core.journal_impact.query_impact_factor", return_value=99.0):
            for mode in ("impact", "bibkey"):
                dialog = MetadataDialog(mode, db=self.db, batch=prepare_batch(self.db, [self.a]))
                self.finish(dialog)
                self.assertTrue(dialog.results[0].values)
                self.assertFalse(dialog.apply_button.isEnabled())
                dialog.reject()
        self.assertEqual(self.db.get_paper_by_id(self.a)["impact_factor"], 3.126)
        self.assertFalse(list(self.root.glob("*before_metadata*")))

    def test_cancel_while_lookup_running_never_applies_partial_batch(self):
        entered, release = Event(), Event()
        def lookup(doi):
            entered.set()
            release.wait(3)
            return {"doi": doi, "volume": "4"}
        batch = prepare_batch(self.db, [self.a, self.b])
        with patch("core.resolver.query_crossref_by_doi", side_effect=lookup) as fetch:
            dialog = MetadataDialog("doi", db=self.db, batch=batch)
            try:
                self.assertTrue(entered.wait(2))
                dialog.reject()
            finally:
                release.set()
                self.finish(dialog)
            fetch.assert_called_once()
        self.assertFalse(dialog.updates)
        self.assertFalse(list(self.root.glob("*before_metadata*")))
