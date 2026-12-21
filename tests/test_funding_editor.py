"""资助号编辑窗口在临时库中操作，取消、确认及批量登记不触碰用户数据。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QDialog

from core.funding_extract import GrantHit
from core.i18n import language, set_language
from db.database import Database
from db.funding import funding_records, record_evidence, save_funding
from db.projects import Project
from ui.funding_editor import FundingEditor
from ui.theme import get_theme


class FundingEditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(set_language, language())
        set_language("zh")
        self.db = Database(str(Path(self.enterContext(TemporaryDirectory())) / "test.db"))

    def edit(self, projects=()):
        dialog = FundingEditor(None, self.db, funding_records(self.db), projects)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        return dialog

    def test_proof_manual_order_and_new_pdf_review(self):
        pid = self.db.upsert_paper(title="Research")
        with self.db.connection() as conn:
            record_evidence(conn, pid, "pdf", "early", [GrantHit("EA123", 1, "First page")])
        dialog = self.edit([Project(name="正式项目", short_name="简称", number="NS123")])
        self.assertIn("简称", dialog.picker.itemText(0))
        dialog.picker.activated.emit(0)
        dialog.numbers.appendPlainText("2025-X；ns123, B2024")
        self.assertIn("3. 2025-X", dialog.preview.text())
        dialog.save.click()
        expected = ("EA123", "NS123", "2025-X", "B2024")
        self.assertEqual(funding_records(self.db)[0].numbers, expected)
        filename = "2026-" + "Research_" * 14 + "final.pdf"
        file_id = self.db.upsert_pdf_file(filename, "final", 1, 1, filename=filename)
        self.db.link_paper_pdf(pid, file_id)
        with self.db.connection() as conn:
            record_evidence(conn, pid, "pdf", "final", [GrantHit("NS123", 6, "Grant NS123")])
        dialog = self.edit()
        self.assertTrue(dialog.sources.currentText().endswith(".pdf"))
        self.assertNotIn(filename, dialog.sources.currentText())
        self.assertEqual(dialog.sources.toolTip(), filename)
        self.assertIn("第 6 页", dialog.excerpts.toPlainText())
        self.assertIn("Grant NS123", dialog.excerpts.toPlainText())
        dialog.use.click()
        self.assertEqual(dialog.numbers.toPlainText(), "NS123")
        dialog.reject()
        self.assertEqual(funding_records(self.db)[0].numbers, expected)
        self.assertTrue(funding_records(self.db)[0].pending)
        dialog = self.edit()
        self.assertIn("保留", dialog.save.text())
        dialog.save.click()
        self.assertFalse(funding_records(self.db)[0].pending)
        self.assertEqual(funding_records(self.db)[0].numbers, expected)

    def test_explicit_none_and_new_evidence_require_review(self):
        pid = self.db.upsert_paper(title="Empty")
        dialog = self.edit()
        self.assertFalse(dialog.save.isEnabled())
        dialog.empty.click()
        dialog.save.click()
        self.assertEqual(funding_records(self.db)[0].mode, "manual")
        with self.db.connection() as conn:
            record_evidence(conn, pid, "pdf", "v1", [GrantHit("G12345", 1, "Grant")])
            record_evidence(conn, pid, "crossref", "ref", [GrantHit("R23456", 0, "Agency")])
        dialog = self.edit()
        self.assertFalse(dialog.use.isEnabled())
        dialog.order.click()
        self.assertTrue(dialog.use.isEnabled())
        dialog.sources.setCurrentIndex(1)
        self.assertFalse(dialog.order.isChecked())
        dialog.use.click()
        self.assertFalse(dialog.empty.isChecked())
        dialog.save.click()
        self.assertEqual(funding_records(self.db)[0].numbers, ("G12345",))

    def test_no_pdf_hits_do_not_clear_manual_order_or_confirm_absence(self):
        pid = self.db.upsert_paper(title="Missing text")
        save_funding(self.db, funding_records(self.db), ("X456", "X123"))
        with self.db.connection() as conn:
            record_evidence(conn, pid, "pdf", "no-hits", [])
        dialog = self.edit()
        self.assertFalse(dialog.empty.isChecked())
        self.assertFalse(dialog.use.isEnabled())
        self.assertIn("未提取", dialog.detected.text())
        dialog.save.click()
        self.assertEqual(funding_records(self.db)[0].numbers, ("X456", "X123"))

    def test_patent_default_single_legacy_opt_in_and_clear(self):
        pid = self.db.upsert_patent(title="Old", grant_number="CN-123", application_date="2000-01-01")
        dialog = self.edit()
        dialog.numbers.setPlainText("001\n002")
        dialog.accept()
        self.assertFalse(dialog.save.isEnabled())
        self.assertEqual(funding_records(self.db)[0].numbers, ())
        dialog.legacy.click()
        dialog.save.click()
        self.assertEqual(funding_records(self.db)[0].numbers, ("001", "002"))
        dialog = self.edit()
        self.assertTrue(dialog.legacy.isChecked())
        dialog.empty.click()
        dialog.save.click()
        self.assertEqual(funding_records(self.db)[0].numbers, ())
        self.assertEqual(self.db.get_patent_by_id(pid)["grant_number"], "CN-123")

    def test_batch_patent_registration_skips_existing(self):
        self.db.upsert_patent(title="registered")
        save_funding(self.db, funding_records(self.db), ("A123",))
        self.db.upsert_patent(title="p2")
        self.db.upsert_patent(title="p3")
        dialog = self.edit()
        self.assertEqual(len(dialog.records), 2)
        dialog.numbers.setPlainText("B234")
        dialog.save.click()
        self.assertEqual([r.numbers for r in funding_records(self.db)], [("A123",), ("B234",), ("B234",)])
        self.assertFalse(self.edit().save.isEnabled())

    def test_narrow_english_layout_and_concurrent_change_preserve_draft(self):
        self.addCleanup(self.app.setStyleSheet, self.app.styleSheet())
        self.app.setStyleSheet(get_theme(True))
        set_language("en")
        self.db.upsert_paper(title="Long title " * 25)
        dialog = self.edit([Project(name="Project " * 30, number="G1")])
        self.assertIn("funding", dialog.windowTitle())
        dialog.resize(440, 300)
        self.app.processEvents()
        self.assertLessEqual(dialog.width(), 440)
        self.assertTrue(dialog.rect().contains(dialog.save.geometry()))
        dialog.numbers.setPlainText("1234")
        save_funding(self.db, funding_records(self.db), ("4567",))
        dialog.save.click()
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertTrue(dialog.error.isVisible())
        self.assertEqual(dialog.numbers.toPlainText(), "1234")
        self.assertEqual(funding_records(self.db)[0].numbers, ("4567",))
