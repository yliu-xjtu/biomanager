"""智能识别入口、单次授权与表单保护。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.metadata import Suggestion, prepare_batch
from core.smart_review import SmartOptions
from db.database import Database
from ui.main_window import MainWindow
from ui.metadata_dialog import MetadataDialog
from ui.smart_review import SmartReviewDialog


class SmartUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Database(str(Path(temp.name) / "demo.db"))
        self.first = self.db.upsert_paper(title="Seasonal forecasts", authors="Alex Ray", year=2024)
        self.second = self.db.upsert_paper(title="Monthly forecasts", authors="Bin Sun; Ming Li", year=2025)
        self.db.upsert_paper(title="Other study", authors="Bin Sun; Ming Li", year=2023, venue="Weather")
        self.db.upsert_patent(title="Example patent", patent_number="ZL202210000001.1", inventors="")
        self.window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(self.window.deleteLater)
        self.enterContext(patch("ui.smart_review.load_settings", return_value={}))
        self.warn = self.enterContext(patch.object(QMessageBox, "warning"))
        self.service = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError))
        self.addCleanup(self.service.assert_not_called)
        self.panel = self.window.detail_panel

    def preview(self, selected, dirty=None):
        dialog = SmartReviewDialog(self.window, self.window.paper_model._data,
                                   self.window._list_filter.review_reasons(), selected, dirty)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_filter_counts_selection_dirty_and_opt_in(self):
        self.assertIn("(2)", self.window.btn_smart.text())
        self.window.search_edit.setText("Seasonal")
        self.assertIn("(1)", self.window.btn_smart.text())
        self.window.search_edit.clear()
        dialog = self.preview({self.second})
        self.assertFalse(dialog.model.isEnabled())
        self.assertEqual([p["id"] for p in dialog.papers], [self.second])
        dialog._select(None)
        self.assertEqual(len(dialog.papers), 2)
        dialog._select(set())
        self.assertFalse(dialog.start.isEnabled())
        dialog = self.preview(set(), self.first)
        self.assertEqual([p["id"] for p in dialog.papers], [self.second])
        self.assertEqual(dialog.options, SmartOptions())
        dialog.online.click()
        self.assertTrue(dialog.options.online)
        self.assertIn("确认联网", dialog.start.text())
        self.assertFalse(self.preview(set()).options.online)

    def test_toolbar_options_delivered_to_worker_once(self):
        config = {"use_llm": True, "api_url": "https://example.org/chat", "api_key": "test", "llm_model": "demo"}
        with patch("ui.smart_review.load_settings", return_value=config):
            def accept(dialog):
                dialog.model.click()
                dialog.reread.click()
                return QDialog.Accepted

            with patch.object(SmartReviewDialog, "exec", accept), patch.object(self.panel, "_review_selected") as run:
                self.window.btn_smart.click()
                run.assert_called_once()
                kwargs = run.call_args.kwargs
                self.assertEqual(run.call_args.args, ("smart",))
                self.assertEqual({p["id"] for p in kwargs["papers"]}, {self.first, self.second})
                options = kwargs["smart_options"]
                self.assertFalse(options.online or options.reread)
                self.assertEqual(options.model["host"], "example.org")
                self.assertNotIn("api_key", repr(options))
            self.assertIsNone(self.preview(set()).options.model)

    def test_changed_title_between_preview_and_start_aborts(self):
        rows = self.preview(set()).papers
        self.db.update_paper(self.first, title="Changed after selection")
        with patch.object(MetadataDialog, "exec") as run:
            self.panel._review_selected("smart", papers=rows, smart_options=SmartOptions(online=True))
            run.assert_not_called()
        self.warn.assert_called_once()

    def test_worker_does_not_preselect_even_empty_fields_or_process_dirty_record(self):
        batch = prepare_batch(self.db, [self.first, self.second])
        result = Suggestion(batch.papers[1], {"venue": "Weather"}, "示例")
        with patch("core.smart_review.suggest_smart", return_value=result) as review:
            dialog = MetadataDialog("smart", self.window, db=self.db, batch=batch, dirty=self.first,
                                    smart_options=SmartOptions())
            self.addCleanup(dialog.deleteLater)
            self.assertTrue(dialog.worker.wait(5000))
            self.app.processEvents()
            review.assert_called_once()
            self.assertEqual(review.call_args.args[2]["id"], self.second)
            self.assertFalse(dialog.updates)
            self.assertFalse(dialog.apply_button.isEnabled())
            dialog.table.item(0, 0).setCheckState(Qt.Checked)
            self.assertEqual(dialog.updates, {self.second: {"venue": "Weather"}})
            dialog.reject()
            self.assertFalse(self.db.get_paper_by_id(self.second)["venue"])

    def test_patent_action_uses_local_inventor_review_and_software_has_no_action(self):
        w = self.window
        w.tab_widget.setCurrentIndex(1)
        self.assertIn("(1)", w.btn_smart.text())
        def choose(dialog):
            self.assertEqual(len(dialog.rows), 1)
            dialog.review_id = dialog.rows[0]["id"]
            return QDialog.Accepted

        with (patch("ui.patent_batch.PatentBatchDialog.exec", choose),
              patch.object(w.patent_detail_panel, "review_inventors") as review):
            w.smart_action.trigger()
            review.assert_called_once()
        w.tab_widget.setCurrentIndex(2)
        self.assertTrue(w.btn_smart.isHidden())
        self.assertFalse(w.smart_action.isEnabled())

    def test_one_click_batch_writes_only_reliable_fields_and_keeps_backup(self):
        batch = prepare_batch(self.db, [self.first, self.second])
        authors = "Alex Ray; Tom Blue"

        def match(title):
            return [{"title": title, "authors": authors if title.startswith("Seasonal") else "Bin Sun; Ming Li",
                     "year": 2024, "venue": "Journal of Forecasting", "doi": "10.1234/" + title.split()[0]}]

        with (patch("core.resolver.query_crossref", side_effect=match),
              patch("core.resolver.query_openalex", side_effect=match),
              patch.object(QMessageBox, "question", return_value=QMessageBox.No) as question):
            dialog = MetadataDialog("smart", self.window, db=self.db, batch=batch,
                                    smart_options=SmartOptions(online=True))
            self.addCleanup(dialog.deleteLater)
            self.assertTrue(dialog.worker.wait(5000))
            self.app.processEvents()
            self.assertEqual(dialog.checked, [{"authors", "venue"}, {"venue"}])
            self.assertIn("写入可靠项", dialog.apply_button.text())
            self.assertEqual(self.db.get_paper_by_id(self.first)["authors"], "Alex Ray")
            # 主动加选 DOI 走单独确认，取消后可以恢复为仅可靠项。
            row = next(i for i in range(dialog.table.rowCount())
                       if dialog.table.item(i, 0).data(Qt.UserRole) == "doi")
            dialog.table.item(row, 0).setCheckState(Qt.Checked)
            dialog.apply_button.click()
            question.assert_called_once()
            self.assertFalse(dialog.backup)
            dialog.reset.click()
            dialog.apply_button.click()
            question.assert_called_once()
            self.assertEqual(dialog.result(), QDialog.Accepted)
            self.assertEqual(Database(str(dialog.backup)).get_paper_by_id(self.first)["authors"], "Alex Ray")
            self.assertEqual(self.db.get_paper_by_id(self.first)["authors"], authors)
            self.assertFalse(self.db.get_paper_by_id(self.first)["doi"])
            self.assertEqual(self.db.get_paper_by_id(self.second)["year"], 2025)
            self.assertEqual(self.db.get_paper_by_id(self.second)["venue"], "Journal of Forecasting")
