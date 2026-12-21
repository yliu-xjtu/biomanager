"""Display translations must never replace stored values or review candidates."""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from core.i18n import language, set_language
from core.metadata import Suggestion
from db.database import Database
from ui.detail_panel import DetailPanel
from ui.metadata_dialog import MetadataDialog
from ui.patent_detail_panel import PatentDetailPanel
from ui.patent_review import PatentReviewDialog
from ui.software_detail_panel import SoftwareDetailPanel


class DetailLanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(set_language, language())
        set_language("en")
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=root))
        self.db = Database(str(Path(root) / "test.db"))

    def test_patent_type_translates_in_form_and_preview_only(self):
        pid = self.db.upsert_patent(title="论文", inventors="刘工", patent_type="实用新型")
        panel = PatentDetailPanel()
        self.addCleanup(panel.deleteLater)
        panel.set_database(self.db, None)
        panel.load_patent(self.db.get_patent_by_id(pid))
        self.assertEqual(panel.patent_type_combo.currentText(), "Utility model")
        self.assertEqual(panel._form()["patent_type"], "实用新型")
        worker = SimpleNamespace(form=panel._form(), warning="", ocr=True, model=False)
        review = PatentReviewDialog(panel, worker, {"patent_type": "外观设计"})
        self.assertEqual(review.table.item(0, 0).text(), "Patent type")
        self.assertEqual(review.table.item(0, 2).text(), "Design")
        review.table.item(0, 0).setCheckState(Qt.Checked)
        self.assertEqual(review.selected(), {"patent_type": "外观设计"})
        panel.patent_type_combo.setCurrentText("Design")
        panel._save()
        saved = self.db.get_patent_by_id(pid)
        self.assertEqual((saved["patent_type"], saved["title"], saved["inventors"]), ("外观设计", "论文", "刘工"))
        set_language("zh")
        reopened = PatentDetailPanel()
        self.addCleanup(reopened.deleteLater)
        reopened.load_patent(saved)
        self.assertEqual(reopened.patent_type_combo.currentText(), "外观设计")

    def test_software_rights_and_custom_values_round_trip(self):
        sid = self.db.upsert_software(software_name="测试软件", rights_scope="署名权")
        panel = SoftwareDetailPanel()
        self.addCleanup(panel.deleteLater)
        panel.set_database(self.db, None)
        panel.load_software(self.db.get_software_by_id(sid))
        self.assertEqual(panel.rights_scope_combo.currentText(), "Authorship")
        panel.rights_scope_combo.setCurrentText("Distribution")
        panel._save()
        saved = self.db.get_software_by_id(sid)
        self.assertEqual((saved["rights_scope"], saved["software_name"]), ("发行权", "测试软件"))
        panel.load_software(dict(saved, rights_scope="自定义权利"))
        self.assertEqual(panel._form()["rights_scope"], "自定义权利")

    def test_paper_labels_do_not_translate_title_or_ocr_candidates(self):
        paper = {"id": 1, "title": "会议", "authors": "李明", "entry_type": "inproceedings"}
        panel = DetailPanel()
        self.addCleanup(panel.deleteLater)
        panel.load_paper(paper)
        self.assertEqual(panel.save_btn.text(), "Save")
        self.assertEqual(panel.entry_type_combo.currentText(), "Conference paper")
        self.assertEqual(panel._form()["entry_type"], "inproceedings")
        suggestion = Suggestion(paper, {"title": "专利"}, "标题")
        dialog = MetadataDialog("ocr", panel, form=paper, suggestion=suggestion)
        self.assertEqual(dialog.windowTitle(), "Review results")
        self.assertEqual(dialog.table.item(0, 0).text(), "Title")
        self.assertEqual(dialog.table.item(0, 1).text(), "会议")
        self.assertEqual(dialog.table.item(0, 2).text(), "专利")
        dialog.table.item(0, 0).setCheckState(Qt.Checked)
        self.assertEqual(dialog.updates[1], {"title": "专利"})
