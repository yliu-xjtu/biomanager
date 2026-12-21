"""使用可重复生成的测试 PDF 模拟首发、校样、正式版和跨年度专利。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

import fitz

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from core.duplicates import pair_for_ids
from core.funding_extract import GrantHit
from core.funding_report import registered, select_records
from core.merge import apply_merge, compare_papers
from core.paper_files import (
    apply_binding,
    detach_files,
    list_paper_files,
    prepare_binding,
)
from core.scanner import get_file_info, import_paper
from db.database import Database
from db.funding import check_index, funding_records, save_funding
from db.projects import Project, ProjectStore
from ui.funding import FundingDialog
from ui.main_window import MainWindow
from ui.merge_dialog import MergeDialog


class FundingWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "settings")))
        self.db = Database(str(self.root / "library.db"))
        self.meta = {"title": "Funding test paper", "authors": "Test User", "year": 2025, "venue": "Example",
                         "doi": "10.1234/paper", "layout": "journal", "text": "Test publication " * 80}
        self.enterContext(patch("core.extractor.extract_metadata_from_pdf", return_value=self.meta))
        self.online = self.enterContext(patch("ui.funding_review.lookup_grants"))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.addCleanup(self.warning.assert_not_called)

    def pdf(self, *numbers, name="paper.pdf"):
        pdf = self.root / name
        with fitz.open() as doc:
            doc.new_page().insert_text((36, 48), "Funding test paper\nAbstract")
            doc.new_page().insert_text((36, 48), "Acknowledgments\nSupported under Grants " + ", ".join(numbers))
            doc.save(str(pdf))
        return pdf

    def scan(self, *numbers, name="paper.pdf"):
        pdf = self.pdf(*numbers, name=name)
        return import_paper(self.db, str(pdf), pdf.name)

    def dialog(self, query=""):
        dialog = FundingDialog(None, self.db, query)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        return dialog

    def test_early_access_manual_proof_final_and_doi_duplicate(self):
        pid = self.scan("11111111", "U21B2018")
        first, = funding_records(self.db)
        self.assertEqual((first.mode, first.numbers, first.evidence[0].hits[0].page),
                         ("pdf", ("11111111", "U21B2018"), 2))
        proof = ("U21B2018", "22222222")
        save_funding(self.db, [first], proof)
        self.assertEqual(self.scan(*proof), pid)
        synced, = funding_records(self.db)
        self.assertFalse(synced.pending)
        self.assertEqual(synced.mode, "manual")
        self.assertEqual(self.scan("33333333", *proof, name="final.pdf"), pid)
        changed, = funding_records(self.db)
        self.assertEqual(changed.numbers, proof)
        self.assertTrue(changed.pending)
        self.assertEqual(changed.evidence[0].filename, "final.pdf")
        save_funding(self.db, [changed], proof)
        self.assertIsNone(import_paper(self.db, str(self.root / "final.pdf"), "final.pdf"))
        self.assertFalse(funding_records(self.db)[0].pending)
        self.meta["doi"] = "10.1234/another"
        self.scan("77777777")
        self.assertNotIn("77777777", str(funding_records(self.db)[0].evidence))
        self.online.assert_not_called()

    def test_late_final_pdf_resolves_superseded_early_access_difference(self):
        self.scan("11111111")
        save_funding(self.db, funding_records(self.db), ("22222222",))
        self.scan("33333333")
        self.assertTrue(funding_records(self.db)[0].pending)
        self.scan("22222222")
        final, = funding_records(self.db)
        self.assertFalse(final.pending)
        self.assertEqual(final.numbers, ("22222222",))
        self.assertEqual(len(final.evidence), 3)

    def test_restoring_identical_content_or_detaching_conflicting_attachment(self):
        pid = self.scan("11111111")
        pdf = self.root / "paper.pdf"
        original = pdf.read_bytes()
        self.scan("22222222")
        self.assertTrue(funding_records(self.db)[0].pending)
        pdf.write_bytes(original)
        import_paper(self.db, str(pdf), pdf.name)
        self.assertFalse(funding_records(self.db)[0].pending)
        self.scan("33333333", name="extra.pdf")
        self.assertTrue(funding_records(self.db)[0].pending)
        files = list_paper_files(self.db, pid)
        detach_files(self.db, files, [files.files[-1].id])
        self.assertFalse(funding_records(self.db)[0].pending)

    def test_ambiguous_replacement_cannot_autofill_blank_record(self):
        self.scan()
        self.meta["doi_uncertain"] = True
        self.scan("11111111")
        record, = funding_records(self.db)
        self.assertTrue(record.pending)
        self.assertFalse(record.numbers)

    def test_replace_bound_pdf_then_merge_keeps_decision_and_evidence(self):
        pid = self.scan("11111111")
        snapshot = list_paper_files(self.db, pid)
        new = self.pdf("22222222", name="typeset.pdf")
        apply_binding(self.db, prepare_binding(self.db, snapshot, new, replace_id=snapshot.files[0].id))
        revised, = funding_records(self.db)
        self.assertTrue(revised.pending)
        self.assertEqual(revised.numbers, ("11111111",))
        save_funding(self.db, [revised], ["22222222"])
        keep = self.db.upsert_paper(title=self.meta["title"], year=2025)
        with self.db.connection() as conn:
            pair = pair_for_ids(conn, pid, keep)
        apply_merge(self.db, compare_papers(self.db, pair), keep, {})
        result, = funding_records(self.db)
        self.assertEqual((result.id, result.numbers, len(result.evidence)), (keep, ("22222222",), 2))

    def test_merge_previews_conflicting_order_and_rejects_before_backup(self):
        first = self.scan("11111111", "22222222")
        second = self.db.upsert_paper(title=self.meta["title"], year=2025)
        save_funding(self.db, [funding_records(self.db)[1]], ["22222222", "11111111"])
        with self.db.connection() as conn:
            pair = pair_for_ids(conn, first, second)
        comparison = compare_papers(self.db, pair)
        dialog = MergeDialog(self.db, comparison)
        self.addCleanup(dialog.deleteLater)
        self.assertFalse(dialog.merge_button.isEnabled())
        self.assertTrue(any(row[0] == "funding" for row in dialog.rows))
        with self.assertRaises(ValueError):
            apply_merge(self.db, comparison, first, {})
        self.assertFalse(any(self.root.glob("*_before_merge_*.db")))
        self.assertEqual(len(funding_records(self.db)), 2)

    def test_scan_old_library_and_lookup_changed_index_without_replacing(self):
        pdf = self.pdf("11111111")
        info = get_file_info(str(pdf))
        self.db.save_import(dict(info, path=pdf.name, parse_status="success"),
                            fields={"title": self.meta["title"], "doi": self.meta["doi"]})
        view = self.dialog("11111111")
        self.assertFalse(view.rows)
        view.local.click()
        self.assertEqual(view.rows[0].numbers, ("11111111",))
        self.online.assert_not_called()
        self.online.return_value = [GrantHit("22222222", 0, "Foundation")]
        with patch.object(QMessageBox, "question", side_effect=[QMessageBox.No, QMessageBox.Yes]):
            view.online.click()
            self.online.assert_not_called()
            view.online.click()
        self.online.assert_called_once_with(self.meta["doi"], self.meta["title"])
        view.search.setText("22222222")
        self.assertEqual(len(view.rows), 1)
        self.assertTrue(view.rows[0].pending)
        self.assertFalse(view.export.isEnabled())
        self.assertEqual(view.rows[0].numbers, ("11111111",))

    def test_number_lookup_without_ledger_then_short_name_and_filing_year_export(self):
        self.db.upsert_paper(title="Paper one", year=2025)
        self.db.upsert_paper(title="Paper two", year=2024)
        self.db.upsert_patent(title="Patent", application_date="2025年06月", grant_date="2026年01月")
        a, b, p = funding_records(self.db)
        save_funding(self.db, [a], ["68412345", "U21B2018"])
        save_funding(self.db, [b], ["U21B2018"])
        save_funding(self.db, [p], ["U21B2018"])
        check = self.dialog("u21b2018")
        self.assertEqual([r.title for r in check.rows], ["Paper two", "Paper one", "Patent"])
        self.assertEqual(check.table.item(1, 4).text(), "2/2")
        self.assertEqual(check.table.item(2, 4).text(), "—")
        check.search.setText("U21B201")
        self.assertFalse(check.rows)
        ProjectStore(self.db).save_project(Project(name="Project full title", short_name="Alpha", number="U21B2018"))
        view = self.dialog("Alpha")
        view.year.setCurrentIndex(view.year.findData("2025"))
        self.assertEqual(len(view.rows), 1)
        view.basis.setCurrentIndex(1)
        self.assertEqual([r.title for r in view.rows], ["Paper one", "Patent"])
        target = self.root / "funded.xlsx"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "")):
            view.export.click()
        self.assertTrue(target.exists(), view.notice.text())
        with ZipFile(target) as book:
            xml = "".join(book.read(name).decode() for name in book.namelist() if name.startswith("xl/worksheets/sheet"))
            for expected in ("Paper one", "2/2", "Patent", "专利按申请日期", "Project full title", "U21B2018"):
                self.assertIn(expected, xml)
            self.assertNotIn("Paper two", xml)

    def test_candidate_never_counts_as_registration_for_another_project(self):
        self.scan("12345678")
        r, = funding_records(self.db)
        check_index(self.db, r, [GrantHit("123456789", 0, "Fund")])
        rows = select_records(funding_records(self.db), "123456789")
        self.assertEqual(len(rows), 1)
        self.assertFalse(registered(rows, "123456789"))
        self.assertFalse(select_records(rows, "123456789", state="registered"))
        self.assertEqual(len(registered(rows, "12345678")), 1)

    def test_tools_and_project_open_same_view_with_and_without_number(self):
        self.scan("12345678")
        ProjectStore(self.db).save_project(Project(name="Full title", short_name="A", number="12345678"))
        window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        window._set_projects(True, persist=False)
        window.project_page._load(window.project_page.projects.copy().popitem()[0])
        queries = []
        with patch.object(FundingDialog, "exec", lambda dialog: queries.append(dialog.query)):
            window.funding_action.trigger()
            window.project_page.funding.click()
        self.assertEqual(queries, ["", "12345678"])
